from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from logging.handlers import RotatingFileHandler
from pathlib import Path

from . import (
    __version__,
    adb as adb_module,
    apk,
    compat,
    config,
    engine,
    instances,
    rom_patch,
    surface,
)


@dataclass
class Running:
    index: int
    pid: int
    proc: subprocess.Popen | None
    surface_proc: subprocess.Popen | None
    surface_id: int | None
    adb_port: int
    started_at: float
    state: str = "starting"
    booted: bool = False
    engine_version: str | None = None


def _ok(data=None) -> dict:
    return {"errcode": 0, "message": "", "return": data if data is not None else {}}


def _fail(message, code: int = 1) -> dict:
    return {"errcode": code, "message": str(message), "return": {}}


def _engine_ok(data=None) -> dict:
    if data is None:
        return {"code": 0, "message": ""}
    return {"code": 0, "message": "", "data": data}


def _png_size(data: bytes) -> tuple[int | None, int | None]:
    if len(data) >= 24 and data[:8] == b"\x89PNG\r\n\x1a\n":
        width = int.from_bytes(data[16:20], "big")
        height = int.from_bytes(data[20:24], "big")
        return width, height
    return None, None


class Manager:
    def __init__(self, cfg: dict, control_port: int, engine_port: int):
        self.cfg = cfg
        self.control_port = control_port
        self.engine_port = engine_port
        self.adb = adb_module.Adb(cfg["adb"])
        self.running: dict[int, Running] = {}
        self.compat_fp = compat.fingerprint(cfg)
        self.lock = threading.RLock()
        self.control_server: ThreadingHTTPServer | None = None
        self.engine_server: ThreadingHTTPServer | None = None
        self.shutting_down = False
        self.logger = logging.getLogger("openmumu")
        self.logger.setLevel(logging.INFO)
        self.logger.propagate = False
        if not self.logger.handlers:
            config.LOG_DIR.mkdir(parents=True, exist_ok=True)
            fh = RotatingFileHandler(
                config.LOG_DIR / "daemon.log", maxBytes=2_000_000, backupCount=3
            )
            fh.setFormatter(
                logging.Formatter("%(asctime)s %(levelname)s %(message)s")
            )
            self.logger.addHandler(fh)
            if sys.stderr.isatty():
                sh = logging.StreamHandler()
                sh.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
                self.logger.addHandler(sh)

    # ---------- lifecycle ----------

    def start(self) -> None:
        self.compat_fp = compat.fingerprint(self.cfg)
        ev = self.compat_evaluation()
        if ev["level"] != "verified":
            self.logger.warning("%s", compat.summary_line(ev))
        else:
            self.logger.info("%s", compat.summary_line(ev))
        if not engine.engine_pids():
            surface.kill_orphans()
        if engine.mumu_player_pids():
            self.logger.warning("MuMuPlayer 正在运行，暂不整理实例索引；open 会被拒绝")
        else:
            instances.ensure_links(self.engine_port, self.control_port)
        self.control_server = ApiServer(
            ("127.0.0.1", self.control_port), Handler, self, "control"
        )
        self.engine_server = ApiServer(
            ("127.0.0.1", self.engine_port), Handler, self, "engine"
        )
        threading.Thread(
            target=self.control_server.serve_forever, daemon=True, name="control-api"
        ).start()
        threading.Thread(
            target=self.engine_server.serve_forever, daemon=True, name="engine-api"
        ).start()
        config.write_json(
            config.DAEMON_PATH,
            {
                "pid": os.getpid(),
                "control_port": self.control_port,
                "engine_port": self.engine_port,
                "started_at": time.time(),
                "version": __version__,
            },
        )
        self.logger.info(
            "daemon started control=%d engine=%d", self.control_port, self.engine_port
        )

    def request_shutdown(self, close_vms: bool = True) -> None:
        if self.shutting_down:
            return
        self.shutting_down = True
        if close_vms:
            for index in list(self.running):
                try:
                    self.close_instance(index)
                except Exception as exc:
                    self.logger.warning("close %s on shutdown failed: %s", index, exc)
        if not engine.engine_pids():
            surface.kill_orphans()
        try:
            config.DAEMON_PATH.unlink()
        except OSError:
            pass
        self.logger.info("daemon stopped")
        time.sleep(0.2)
        os._exit(0)

    # ---------- helpers ----------

    def compat_evaluation(self) -> dict:
        return compat.evaluate(self.compat_fp, compat.load_manifest(), compat.load_state())

    def refresh_compat(self) -> dict:
        self.compat_fp = compat.fingerprint(self.cfg)
        return self.compat_fp

    def _cap(self, name: str, ok: bool, detail: str | None = None) -> None:
        compat.record_capability(self.compat_fp, name, ok, detail)

    def log_engine_api(self, path: str, body: str) -> None:
        path_log = config.LOG_DIR / "engine-api.log"
        try:
            if path_log.exists() and path_log.stat().st_size > 5_000_000:
                path_log.replace(config.LOG_DIR / "engine-api.log.1")
            with path_log.open("a") as fh:
                fh.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {path} {body}\n")
        except OSError:
            pass

    def running_for(self, index: int) -> Running | None:
        with self.lock:
            item = self.running.get(index)
            if item and item.proc is not None and item.proc.poll() is not None:
                self.running.pop(index, None)
                return None
            return item

    def require_running(self, index: int) -> Running:
        item = self.running_for(index)
        if item:
            return item
        pid = engine.find_pid(index)
        if pid:
            vm = instances.load_vm(index) or {}
            item = Running(
                index=index,
                pid=pid,
                proc=None,
                surface_proc=None,
                surface_id=None,
                adb_port=int(vm.get("adbPort", 0)),
                started_at=0,
                state="running",
            )
            try:
                item.booted = self.adb.shell(
                    item.adb_port, "getprop sys.boot_completed", timeout=5
                ).strip() == "1"
            except Exception:
                pass
            return item
        raise RuntimeError(f"实例 {index} 未运行")

    def info(self, index: int) -> dict:
        return instances.instance_info(index, self.running_for(index))

    def list_instances(self) -> list[dict]:
        result = []
        for index in instances.discover():
            try:
                result.append(self.info(index))
            except Exception as exc:
                result.append({"index": index, "state": "error", "error": str(exc)})
        return result

    def _boot_waiter(self, index: int, running: Running) -> None:
        timeout = 180
        ok = False
        try:
            self.adb.connect(running.adb_port, timeout=30)
            deadline = time.time() + timeout
            while time.time() < deadline and not self.shutting_down:
                if running.proc is not None and running.proc.poll() is not None:
                    break
                value = self.adb.shell(
                    running.adb_port, "getprop sys.boot_completed", timeout=5
                ).strip()
                if value == "1":
                    ok = True
                    break
                time.sleep(1)
        except Exception:
            pass
        with self.lock:
            current = self.running.get(index)
            if current is running:
                running.booted = ok
                if ok and running.state not in ("stopping", "stopped"):
                    running.state = "running"
        if ok:
            self._cap("boot", True)
            self.logger.info("instance %d boot completed", index)

    def _monitor(self, index: int, running: Running) -> None:
        proc = running.proc
        if proc is None:
            return
        code = proc.wait()
        with self.lock:
            current = self.running.get(index)
            if current is running:
                current.state = "stopped"
                self.running.pop(index, None)
        surface.stop_surface(running.surface_proc)
        self.logger.info("instance %d engine exited code=%s", index, code)

    # ---------- device operations ----------

    def open_instance(self, index: int, strict: bool = False) -> dict:
        vm = instances.load_vm(index)
        if vm is None:
            raise RuntimeError(f"实例 {index} 不存在")
        existing = self.running_for(index)
        if existing:
            return self.info(index)
        pid = engine.find_pid(index)
        if pid:
            return self.info(index)
        data_version = engine.data_app_version(index)
        launch_cfg = engine.engine_config_for_data_version(self.cfg, data_version)
        fp = compat.fingerprint(launch_cfg)
        ev = compat.evaluate(fp)
        if ev["level"] == "incompatible":
            raise RuntimeError(
                "兼容性检查失败：" + "；".join(ev["reasons"]) + "。"
                + " ".join(ev["remediation"])
            )
        if strict and ev["level"] != "verified":
            raise RuntimeError(
                f"兼容性等级为 {ev['level']}，--strict 拒绝启动。"
                + " ".join(ev["reasons"]) + " " + " ".join(ev["remediation"])
            )
        if ev["level"] != "verified":
            self.logger.warning("%s", compat.summary_line(ev))
        if not Path(launch_cfg["engine"]).exists():
            raise RuntimeError(
                f"实例 {index} 的数据盘来自 MuMu {data_version}，但对应引擎未准备；"
                "请运行 mumuctl setup"
            )
        if data_version == "1.9.8":
            try:
                rom_result = rom_patch.ensure_system_image(launch_cfg, data_version)
                if rom_result.get("status") == "patched":
                    self.logger.info("guest ROM stability patch applied")
            except rom_patch.RomPatchError as exc:
                raise RuntimeError(f"Guest 稳定性补丁检查失败：{exc}") from exc
        players = engine.mumu_player_pids()
        if players:
            raise RuntimeError("请先退出 MuMuPlayer / MuMuInstaller，避免端口与实例数据冲突")
        instances.ensure_links(self.engine_port, self.control_port)
        adb_port = int(vm.get("adbPort", 0))
        android_port = int(vm.get("androidPort", 0) or 0)
        frontend_port = int(vm.get("frontendPort", 0) or 0)
        if not adb_port:
            raise RuntimeError(f"实例 {index} 缺少 adbPort 配置")
        used = instances.used_ports() - {adb_port, android_port, frontend_port}
        changed = False

        def pick(preferred: int) -> int:
            for candidate in range(preferred, preferred + 64):
                if candidate not in used and config.port_is_free(candidate):
                    used.add(candidate)
                    return candidate
            raise RuntimeError(f"无法为实例 {index} 分配空闲端口")

        if not config.port_is_free(adb_port):
            adb_port = pick(adb_port + 1)
            vm["adbPort"] = adb_port
            changed = True
        if android_port and not config.port_is_free(android_port):
            android_port = pick(android_port + 1)
            vm["androidPort"] = android_port
            changed = True
        if frontend_port and not config.port_is_free(frontend_port):
            frontend_port = pick(frontend_port + 1)
            vm["frontendPort"] = frontend_port
            changed = True
        if changed:
            instances.save_vm(index, vm)
        surface_proc = None
        try:
            surface_proc, surface_id = surface.create_surface(
                int(self.cfg.get("thumbnail_width", 320)),
                int(self.cfg.get("thumbnail_height", 180)),
                self.cfg,
            )
            log_file = config.LOG_DIR / f"vm-{index}.log"
            proc, adb_port = engine.launch(
                launch_cfg,
                index,
                adb_port,
                self.engine_port,
                surface_id,
                log_file,
                ignore_ports={android_port, frontend_port},
            )
        except Exception as exc:
            surface.stop_surface(surface_proc)
            compat.record_launch(fp, False, str(exc))
            raise
        compat.record_launch(fp, True)
        if vm.get("adbPort") != adb_port:
            vm["adbPort"] = adb_port
            instances.save_vm(index, vm)
        running = Running(
            index=index,
            pid=proc.pid,
            proc=proc,
            surface_proc=surface_proc,
            surface_id=surface_id,
            adb_port=adb_port,
            started_at=time.time(),
            state="starting",
            engine_version=data_version,
        )
        with self.lock:
            self.running[index] = running
            others = [item for item in self.running if item != index]
        if others:
            self._cap("multi_instance", True, f"{len(others) + 1} instances running")
        self.logger.info("instance %d launched pid=%d surface=%s", index, proc.pid, surface_id)
        threading.Thread(
            target=self._monitor, args=(index, running), daemon=True, name=f"monitor-{index}"
        ).start()
        threading.Thread(
            target=self._boot_waiter, args=(index, running), daemon=True, name=f"boot-{index}"
        ).start()
        return self.info(index)

    def close_instance(self, index: int) -> dict:
        with self.lock:
            running = self.running.get(index)
        pid = running.pid if running else engine.find_pid(index)
        if not pid:
            return self.info(index)
        vm = instances.load_vm(index) or {}
        adb_port = running.adb_port if running else int(vm.get("adbPort", 0) or 0)
        if running:
            running.state = "stopping"
        self.logger.info("closing instance %d pid=%d", index, pid)
        engine.stop(pid, adb_port, self.cfg)
        if running:
            surface.stop_surface(running.surface_proc)
        with self.lock:
            self.running.pop(index, None)
        if not engine.engine_pids():
            surface.kill_orphans()
        return self.info(index)

    def restart_instance(self, index: int, strict: bool = False) -> dict:
        self.close_instance(index)
        return self.open_instance(index, strict=strict)

    def wait_boot(self, index: int, timeout: float = 180) -> dict:
        running = self.running_for(index)
        if not running:
            running = self.require_running(index)
        try:
            ok = self.adb.wait_boot(running.adb_port, timeout=timeout)
        except Exception as exc:
            self._cap("boot", False, str(exc))
            raise
        if not ok:
            self._cap("boot", False, "wait_boot timeout")
            raise RuntimeError(f"实例 {index} 在 {timeout:.0f}s 内未完成启动")
        self._cap("boot", True)
        running.booted = True
        running.state = "running"
        with self.lock:
            current = self.running.get(index)
            if current:
                current.booted = True
                current.state = "running"
        return self.info(index)

    def probe(self, index: int, timeout: float = 180, close_after: bool = False) -> dict:
        was_running = self.running_for(index) is not None or engine.find_pid(index) is not None
        opened = False
        try:
            if not was_running:
                self.open_instance(index)
                opened = True
            self.wait_boot(index, timeout=timeout)
            running = self.require_running(index)
            port = running.adb_port
            results: dict[str, dict] = {}

            def run(name, fn):
                try:
                    value = fn()
                    ok = value if isinstance(value, bool) else True
                    detail = value[:160] if isinstance(value, str) else None
                    results[name] = {"ok": bool(ok), "detail": detail}
                except Exception as exc:
                    results[name] = {"ok": False, "detail": str(exc)[:300]}

            run("adb", lambda: self.adb.connect(port, timeout=5) or True)
            run("boot", lambda: self.adb.shell(port, "getprop sys.boot_completed").strip() == "1")
            run("display", lambda: "Physical size" in self.adb.shell(port, "wm size"))
            run("shell", lambda: bool(self.adb.shell(port, "getprop ro.product.model").strip()))
            run("screenshot", lambda: len(self.adb.screenshot(port)) > 100)
            run("ui", lambda: "<hierarchy" in self.adb.ui_dump(port))
            run("input", lambda: self.adb.shell_rc(port, "input keyevent 0")[0] == 0)
            run("logcat", lambda: isinstance(self.adb.logcat(port, 1), str))

            def file_check():
                local = Path(tempfile.mktemp(prefix="openmumu-probe-"))
                pulled = Path(tempfile.mktemp(prefix="openmumu-probe-pull-"))
                remote = "/data/local/tmp/openmumu_probe.txt"
                try:
                    local.write_text("openmumu-probe")
                    self.adb.push(port, str(local), remote)
                    self.adb.pull(port, remote, str(pulled))
                    if pulled.read_text() != "openmumu-probe":
                        raise RuntimeError("push/pull roundtrip mismatch")
                    self.adb.shell(port, f"rm -f {remote}", timeout=10)
                    return True
                finally:
                    for path in (local, pulled):
                        try:
                            path.unlink()
                        except OSError:
                            pass

            run("file", file_check)
            with self.lock:
                others = [item for item in self.running if item != index]
            if others:
                other = self.running[others[0]]
                run("multi_instance", lambda: self.adb.connect(other.adb_port, timeout=5) or True)
            compat.record_probe(self.compat_fp, results, index)
            if close_after and opened:
                self.close_instance(index)
            return {"index": index, "results": results, "compat": self.compat_evaluation()}
        except Exception as exc:
            compat.record_probe(self.compat_fp, {"launch": {"ok": False, "detail": str(exc)[:300]}}, index)
            if close_after and opened:
                try:
                    self.close_instance(index)
                except Exception:
                    pass
            raise

    def hide_all(self) -> list[int]:
        pids = []
        with self.lock:
            pids.extend(item.pid for item in self.running.values())
        pids.extend(engine.engine_pids())
        for pid in sorted(set(pids)):
            engine.set_visible(pid, False)
        return sorted(set(pids))

    def show_all(self) -> list[int]:
        pids = []
        with self.lock:
            pids.extend(item.pid for item in self.running.values())
        pids.extend(engine.engine_pids())
        for pid in sorted(set(pids)):
            engine.set_visible(pid, True)
        return sorted(set(pids))

    # ---------- engine API ----------

    def handle_engine(self, path: str, payload: dict) -> dict:
        self.log_engine_api(path, json.dumps(payload, ensure_ascii=False))
        if path.startswith("/api/player/") and not compat.is_known_engine_api(path):
            compat.record_unknown_endpoint(self.compat_fp, path)
        index = payload.get("index")
        if isinstance(index, str) and index.isdigit():
            index = int(index)
        if path == "/api/player/authentication":
            live_cfg = config.load_config()
            auth = dict(live_cfg.get("authentication") or {})
            auth.setdefault("isAuthed", True)
            auth.setdefault("payed", True)
            return _engine_ok(auth)
        if path == "/api/player/request_account_info":
            live_cfg = config.load_config()
            account = live_cfg.get("account_info")
            far_future = int(time.time()) + 10 * 365 * 86400
            auth_info = {
                "userId": str(live_cfg.get("user_id") or "openmumu"),
                "nickname": "OpenMuMu",
                "payedStatus": 1,
                "payedOutTime": far_future,
                "memberType": 1,
                "memberTrialStatus": 1,
            }
            if account is None:
                account = {
                    **auth_info,
                    "accountAuthInfo": auth_info,
                    "currentDeviceStatus": 1,
                    "enabledDeviceCount": 1,
                    "memberPrivilegeEnable": True,
                }
            return _engine_ok(account)
        if path == "/api/player/request_device_id":
            return _engine_ok(
                {
                    "deviceId": str(
                        self.cfg.get("device_id")
                        or config.platform_uuid().lower()
                    )
                }
            )
        if path == "/api/player/is_active":
            return _engine_ok()
        if path == "/api/player/state":
            state = payload.get("state")
            if isinstance(index, int):
                with self.lock:
                    running = self.running.get(index)
                    if running:
                        if state in ("beginLaunch",):
                            running.state = "starting"
                        elif state in ("finishLaunch",):
                            running.state = "running"
                        elif state in ("beginToClose", "terminate"):
                            running.state = "stopping"
                        elif state in ("finishClose",):
                            running.state = "stopped"
            return _engine_ok({})
        if path in (
            "/api/player/terminate",
            "/api/player/terminateWithoutCheckAgain",
        ):
            if isinstance(index, int):
                with self.lock:
                    running = self.running.get(index)
                    if running:
                        running.state = "stopping"
            return _engine_ok({})
        if path == "/api/player/install_apk":
            return _engine_ok()
        return _engine_ok()

    # ---------- control API ----------

    def health(self) -> dict:
        running = []
        with self.lock:
            for index, item in self.running.items():
                running.append(
                    {
                        "index": index,
                        "pid": item.pid,
                        "state": item.state,
                        "booted": item.booted,
                        "adb_port": item.adb_port,
                    }
                )
        ev = self.compat_evaluation()
        return _ok(
            {
                "version": __version__,
                "pid": os.getpid(),
                "control_port": self.control_port,
                "engine_port": self.engine_port,
                "running": running,
                "instances": len(instances.discover()),
                "token_key_ready": bool(config.token_key(self.cfg)),
                "compat": {
                    "level": ev["level"],
                    "version": ev["fingerprint"].get("mumu_version"),
                    "reasons": ev["reasons"],
                    "unknown_endpoints": ev["unknown_endpoints"],
                },
            }
        )

    def handle_control(self, path: str, payload: dict) -> dict:
        try:
            if path == "/health":
                return self.health()
            if path == "/compat":
                return _ok(self.compat_evaluation())
            if path == "/compat/probe":
                params = payload.get("params") or payload
                return _ok(
                    self.probe(
                        int(params.get("index")),
                        float(params.get("timeout", 180)),
                        bool(params.get("close")),
                    )
                )
            if path == "/shutdown":
                threading.Thread(
                    target=self.request_shutdown, kwargs={"close_vms": True}, daemon=True
                ).start()
                return _ok({"shutdown": True})
            if path == "/device":
                return self._device_action(payload)
            if path == "/device/app":
                return self._app_action(payload)
            if path == "/device/cmd":
                return self._cmd_action(payload)
            if path == "/device/screen":
                return self._screen_action(payload)
            if path == "/device/input":
                return self._input_action(payload)
            if path == "/device/ui":
                return self._ui_action(payload)
            if path == "/device/file":
                return self._file_action(payload)
            if path == "/device/logcat":
                return self._logcat_action(payload)
            if path == "/device/wait":
                return self._wait_action(payload)
            return _fail(f"未知接口：{path}", 404)
        except Exception as exc:
            self.logger.warning("control %s failed: %s", path, exc)
            return _fail(exc)

    def _device_action(self, payload: dict) -> dict:
        action = payload.get("action")
        params = payload.get("params") or {}
        index = params.get("index")
        if isinstance(index, str) and index.isdigit():
            index = int(index)
        if action == "show":
            items = self.list_instances()
            return _ok({"indexs": [item["index"] for item in items], "instances": items})
        if action == "info":
            return _ok(self.info(int(index)))
        if action == "open":
            return _ok(
                self.open_instance(int(index), strict=bool(params.get("strict")))
            )
        if action == "close":
            return _ok(self.close_instance(int(index)))
        if action == "restart":
            return _ok(
                self.restart_instance(int(index), strict=bool(params.get("strict")))
            )
        if action in ("create", "clone", "delete") and engine.mumu_player_pids():
            raise RuntimeError("请先退出 MuMuPlayer / MuMuInstaller，再修改实例")
        if action == "create":
            name = params.get("name")
            preset = params.get("preset") or params.get("type") or "phone"
            try:
                result = instances.create_instance(self.cfg, name=name, preset=preset)
                self._cap("create", True)
                return _ok(result)
            except Exception as exc:
                self._cap("create", False, str(exc))
                raise
        if action == "clone":
            try:
                result = instances.clone_instance(
                    self.cfg, int(index), name=params.get("name")
                )
                self._cap("clone", True)
                return _ok(result)
            except Exception as exc:
                self._cap("clone", False, str(exc))
                raise
        if action == "delete":
            try:
                self.close_instance(int(index))
                instances.delete_instance(int(index), purge=bool(params.get("purge")))
                self._cap("delete", True)
                return _ok({"index": int(index), "deleted": True})
            except Exception as exc:
                self._cap("delete", False, str(exc))
                raise
        if action == "hide":
            result = {"pids": self.hide_all()}
            self._cap("hide", True)
            return _ok(result)
        if action in ("show_window", "show-window"):
            return _ok({"pids": self.show_all()})
        if action == "hide_window":
            return _ok({"pids": self.hide_all()})
        if action == "config":
            setting = params.get("setting") or {}
            try:
                result = instances.set_config(int(index), setting)
                self._cap("config", True)
                return _ok(result)
            except Exception as exc:
                self._cap("config", False, str(exc))
                raise
        if action == "config_get":
            return _ok(
                {
                    "index": int(index),
                    "setting": instances.get_config(int(index), params.get("key")),
                }
            )
        if action == "wait":
            return _ok(self.wait_boot(int(index), float(params.get("timeout", 180))))
        return _fail(f"未知设备动作：{action}")

    def _app_action(self, payload: dict) -> dict:
        action = payload.get("action")
        params = payload.get("params") or {}
        index = int(params.get("index"))
        running = self.require_running(index)
        port = running.adb_port
        if action == "install":
            path = params.get("path")
            if not path:
                raise RuntimeError("缺少 APK 路径")
            before = self.adb.third_party_packages(port)
            try:
                ok, output = self.adb.install(port, path)
            except Exception as exc:
                self._cap("install", False, str(exc))
                raise
            if not ok:
                self._cap("install", False, output)
                raise RuntimeError(f"安装失败：{output}")
            self._cap("install", True)
            package = apk.package_name(path)
            if not package:
                after = self.adb.third_party_packages(port)
                new = after - before
                package = sorted(new)[0] if len(new) == 1 else None
            return _ok(
                {
                    "callback": {"return": {"packageName": package}},
                    "package": package,
                    "output": output,
                }
            )
        if action == "uninstall":
            package = params.get("package")
            if not package:
                raise RuntimeError("缺少 package")
            ok, output = self.adb.uninstall(port, package)
            if not ok:
                raise RuntimeError(f"卸载失败：{output}")
            return _ok({"callback": {"message": "OK"}, "output": output})
        if action == "open":
            package = params.get("package")
            if not package:
                raise RuntimeError("缺少 package")
            output = self.adb.start_app(port, package)
            return _ok({"callback": {"message": "OK"}, "output": output})
        if action == "close":
            package = params.get("package")
            if not package:
                raise RuntimeError("缺少 package")
            output = self.adb.force_stop(port, package)
            return _ok({"callback": {"message": "OK"}, "output": output})
        if action == "status":
            package = params.get("package")
            if not package:
                raise RuntimeError("缺少 package")
            installed = self.adb.package_installed(port, package)
            return _ok(
                {
                    "package": package,
                    "status": "installed" if installed else "not_installed",
                    "installed": installed,
                }
            )
        return _fail(f"未知应用动作：{action}")

    def _cmd_action(self, payload: dict) -> dict:
        action = payload.get("action")
        params = payload.get("params") or {}
        index = int(params.get("index"))
        running = self.require_running(index)
        port = running.adb_port
        if action == "run":
            command = params.get("cmd")
            if not command:
                raise RuntimeError("缺少 cmd")
            code, output = self.adb.shell_rc(port, command, timeout=180)
            self._cap("shell", True)
            return _ok(
                {
                    "callback": {"return": {"output": output, "exit_code": code}},
                    "output": output,
                    "exit_code": code,
                }
            )
        if action == "tools":
            tool = str(params.get("cmd") or "")
            mapping = {
                "goBack": "back",
                "goHome": "home",
                "goRecent": "recent",
                "volumeUp": "volume_up",
                "volumeDown": "volume_down",
            }
            self.adb.key(port, mapping.get(tool, tool))
            self._cap("input", True)
            return _ok({"callback": {"message": "OK"}})
        return _fail(f"未知命令动作：{action}")

    def _screen_action(self, payload: dict) -> dict:
        params = payload.get("params") or payload
        index = int(params.get("index"))
        running = self.require_running(index)
        try:
            data = self.adb.screenshot(running.adb_port)
        except Exception as exc:
            self._cap("screenshot", False, str(exc))
            raise
        self._cap("screenshot", True)
        width, height = _png_size(data)
        path = params.get("path")
        if path:
            target = Path(path).expanduser()
        else:
            folder = config.LOG_DIR / "screenshots"
            folder.mkdir(parents=True, exist_ok=True)
            target = folder / f"vm-{index}-{int(time.time() * 1000)}.png"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        result = {
            "path": str(target),
            "size": len(data),
            "width": width,
            "height": height,
        }
        if params.get("base64"):
            import base64 as b64

            result["base64"] = b64.b64encode(data).decode("ascii")
        return _ok(result)

    def _input_action(self, payload: dict) -> dict:
        params = payload.get("params") or payload
        index = int(params.get("index"))
        running = self.require_running(index)
        port = running.adb_port
        kind = params.get("kind")
        if kind == "tap":
            output = self.adb.tap(port, int(params.get("x", 0)), int(params.get("y", 0)))
        elif kind == "swipe":
            output = self.adb.swipe(
                port,
                int(params.get("x1", 0)),
                int(params.get("y1", 0)),
                int(params.get("x2", 0)),
                int(params.get("y2", 0)),
                int(params.get("duration", 300)),
            )
        elif kind == "text":
            output = self.adb.text(port, str(params.get("text", "")))
        elif kind == "key":
            output = self.adb.key(port, str(params.get("key", "")))
        else:
            raise RuntimeError(f"未知输入类型：{kind}")
        return _ok({"output": output})

    def _ui_action(self, payload: dict) -> dict:
        params = payload.get("params") or payload
        index = int(params.get("index"))
        running = self.require_running(index)
        try:
            xml = self.adb.ui_dump(running.adb_port)
        except Exception as exc:
            self._cap("ui", False, str(exc))
            raise
        self._cap("ui", True)
        result = {"xml": xml, "length": len(xml)}
        path = params.get("path")
        if path:
            target = Path(path).expanduser()
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(xml)
            result["path"] = str(target)
        return _ok(result)

    def _file_action(self, payload: dict) -> dict:
        params = payload.get("params") or payload
        index = int(params.get("index"))
        running = self.require_running(index)
        action = params.get("action")
        if action == "push":
            output = self.adb.push(
                running.adb_port, str(params.get("local")), str(params.get("remote"))
            )
        elif action == "pull":
            output = self.adb.pull(
                running.adb_port, str(params.get("remote")), str(params.get("local"))
            )
        else:
            raise RuntimeError(f"未知文件动作：{action}")
        return _ok({"output": output})

    def _logcat_action(self, payload: dict) -> dict:
        params = payload.get("params") or payload
        index = int(params.get("index"))
        running = self.require_running(index)
        lines = int(params.get("lines", 200))
        return _ok({"output": self.adb.logcat(running.adb_port, lines)})

    def _wait_action(self, payload: dict) -> dict:
        params = payload.get("params") or payload
        index = int(params.get("index"))
        return _ok(self.wait_boot(index, float(params.get("timeout", 180))))


class ApiServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr, handler, manager: Manager, kind: str):
        super().__init__(addr, handler)
        self.manager = manager
        self.kind = kind


class Handler(BaseHTTPRequestHandler):
    server_version = f"OpenMuMu/{__version__}"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def _read_payload(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if not length:
            return {}
        raw = self.rfile.read(length)
        try:
            value = json.loads(raw.decode("utf-8"))
            return value if isinstance(value, dict) else {}
        except (json.JSONDecodeError, UnicodeDecodeError):
            return {}

    def _send(self, payload: dict, status: int = 200) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(raw)

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if self.server.kind == "engine" or path.startswith("/api/player/"):
            query = {}
            if "?" in self.path:
                from urllib.parse import parse_qs
                parsed = parse_qs(self.path.split("?", 1)[1])
                query = {k: v[-1] for k, v in parsed.items()}
            self.server.manager.log_engine_api(
                "GET " + path, json.dumps(query, ensure_ascii=False)
            )
            self._send(self.server.manager.handle_engine(path, query))
        elif self.server.kind == "control" and path == "/health":
            self._send(self.server.manager.health())
        elif self.server.kind == "control" and path == "/compat":
            self._send(_ok(self.server.manager.compat_evaluation()))
        else:
            self._send(_fail("not found", 404), 404)

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        payload = self._read_payload()
        if self.server.kind == "engine" or path.startswith("/api/player/"):
            self._send(self.server.manager.handle_engine(path, payload))
        else:
            self._send(self.server.manager.handle_control(path, payload))


def _health(port: int) -> dict | None:
    try:
        with urllib.request.urlopen(
            f"http://127.0.0.1:{port}/health", timeout=1.5
        ) as response:
            data = json.loads(response.read().decode("utf-8"))
        if data.get("errcode") == 0:
            return data.get("return")
    except (OSError, urllib.error.URLError, json.JSONDecodeError):
        return None
    return None


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="OpenMuMu 本地模拟器管理器")
    parser.add_argument("--control-port", type=int, default=None)
    parser.add_argument("--engine-port", type=int, default=None)
    parser.add_argument("--daemon", action="store_true", help="后台模式（由 mumuctl 启动）")
    parser.add_argument("--keep-vms", action="store_true", help="退出时保留运行中的实例")
    args = parser.parse_args(argv)

    cfg = config.load_config()
    existing = config.read_json(config.DAEMON_PATH, {}) or {}
    if existing.get("pid") and _health(int(existing.get("control_port", 0))):
        print(json.dumps({"errcode": 0, "return": existing}, ensure_ascii=False))
        return 0

    control_port = config.free_port(args.control_port or int(cfg["control_port"]))
    engine_port = config.free_port(args.engine_port or int(cfg["engine_api_port"]))
    if engine_port == control_port:
        engine_port = config.free_port(engine_port + 1)

    manager = Manager(cfg, control_port, engine_port)
    manager.start()

    def handle_signal(signum, frame):
        manager.request_shutdown(close_vms=not args.keep_vms)

    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)

    if not args.daemon:
        print(
            json.dumps(
                {
                    "errcode": 0,
                    "return": {
                        "pid": os.getpid(),
                        "control_port": control_port,
                        "engine_port": engine_port,
                    },
                },
                ensure_ascii=False,
            )
        )
    while True:
        time.sleep(1)


if __name__ == "__main__":
    raise SystemExit(main())
