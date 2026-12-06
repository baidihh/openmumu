from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

from . import config


class MuMuError(RuntimeError):
    pass


def daemon_info() -> dict | None:
    info = config.read_json(config.DAEMON_PATH, None)
    if not info:
        return None
    try:
        with urllib.request.urlopen(
            f"http://127.0.0.1:{int(info['control_port'])}/health", timeout=1.5
        ) as response:
            payload = json.loads(response.read().decode("utf-8"))
        if payload.get("errcode") == 0:
            return payload.get("return") or info
    except (OSError, urllib.error.URLError, json.JSONDecodeError, KeyError):
        return None
    return None


def start_daemon(timeout: float = 20.0) -> dict:
    info = daemon_info()
    if info:
        return info
    config.ensure_dirs()
    package_root = Path(__file__).resolve().parents[1]
    log_path = config.LOG_DIR / "daemon.out"
    log = log_path.open("ab")
    env = os.environ.copy()
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(package_root) + (":" + existing if existing else "")
    proc = subprocess.Popen(
        [sys.executable, "-m", "openmumu.daemon", "--daemon"],
        cwd=str(package_root),
        env=env,
        stdout=log,
        stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL,
        start_new_session=True,
    )
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc.poll() is not None:
            break
        info = daemon_info()
        if info:
            return info
        time.sleep(0.3)
    tail = ""
    try:
        tail = "\n".join(
            log_path.read_text(errors="replace").splitlines()[-20:]
        )
    except OSError:
        pass
    raise MuMuError(f"守护进程启动失败\n{tail}")


def stop_daemon(timeout: float = 60.0) -> None:
    info = daemon_info() or config.read_json(config.DAEMON_PATH, None)
    if not info:
        return
    port = int(info.get("control_port") or 0)
    pid = int(info.get("pid") or 0)
    try:
        request = urllib.request.Request(
            f"http://127.0.0.1:{port}/shutdown",
            data=b"{}",
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        urllib.request.urlopen(request, timeout=3).read()
    except (OSError, urllib.error.URLError):
        pass
    deadline = time.time() + timeout
    while time.time() < deadline:
        if daemon_info() is None and not _pid_alive(pid):
            break
        time.sleep(0.5)
    if _pid_alive(pid):
        import signal

        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
        time.sleep(1)
        if _pid_alive(pid):
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
    try:
        config.DAEMON_PATH.unlink()
    except OSError:
        pass


def _pid_alive(pid: int) -> bool:
    if not pid:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


class Client:
    def __init__(self, port: int | None = None, autostart: bool = True):
        info = daemon_info()
        if not info:
            if not autostart:
                raise MuMuError("OpenMuMu 守护进程未运行")
            info = start_daemon()
        self.port = int(port or info["control_port"])
        self.daemon_info = info

    def _parse(self, body: str) -> dict:
        try:
            payload_out = json.loads(body)
        except json.JSONDecodeError as exc:
            raise MuMuError(f"守护进程返回非 JSON：{body[:200]}") from exc
        if payload_out.get("errcode") != 0:
            raise MuMuError(payload_out.get("message") or "未知错误")
        return payload_out.get("return") or {}

    def get(self, path: str, timeout: float = 30) -> dict:
        try:
            with urllib.request.urlopen(
                f"http://127.0.0.1:{self.port}{path}", timeout=timeout
            ) as response:
                body = response.read().decode("utf-8")
        except (OSError, urllib.error.URLError) as exc:
            raise MuMuError(f"无法连接 OpenMuMu 守护进程：{exc}") from exc
        return self._parse(body)

    def raw(self, path: str, payload: dict, timeout: float = 180) -> dict:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}",
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                body = response.read().decode("utf-8")
        except (OSError, urllib.error.URLError) as exc:
            raise MuMuError(f"无法连接 OpenMuMu 守护进程：{exc}") from exc
        return self._parse(body)

    def device(self, action: str, **params):
        payload = {"action": action}
        if params:
            payload["params"] = params
        return self.raw("/device", payload)

    def list(self) -> list[dict]:
        return self.device("show").get("instances", [])

    def info(self, index: int) -> dict:
        return self.device("info", index=index)

    def open(self, index: int, strict: bool = False) -> dict:
        return self.device("open", index=index, strict=strict)

    def close(self, index: int) -> dict:
        return self.device("close", index=index)

    def restart(self, index: int, strict: bool = False) -> dict:
        return self.device("restart", index=index, strict=strict)

    def compat(self) -> dict:
        return self.get("/compat")

    def probe(self, index: int, timeout: float = 180, close: bool = False) -> dict:
        return self.raw(
            "/compat/probe",
            {"params": {"index": index, "timeout": timeout, "close": close}},
            timeout=timeout + 60,
        )

    def create(self, name: str | None = None, preset: str = "phone") -> dict:
        return self.device("create", name=name, preset=preset)

    def clone(self, index: int, name: str | None = None) -> dict:
        return self.device("clone", index=index, name=name)

    def delete(self, index: int, purge: bool = False) -> dict:
        return self.device("delete", index=index, purge=purge)

    def wait_boot(self, index: int, timeout: float = 180) -> dict:
        return self.raw("/device/wait", {"params": {"index": index, "timeout": timeout}}, timeout=timeout + 30)

    def install(self, index: int, path: str) -> dict:
        return self.raw(
            "/device/app",
            {"action": "install", "params": {"index": index, "path": os.path.abspath(path)}},
            timeout=360,
        )

    def uninstall(self, index: int, package: str) -> dict:
        return self.raw(
            "/device/app",
            {"action": "uninstall", "params": {"index": index, "package": package}},
        )

    def app_open(self, index: int, package: str) -> dict:
        return self.raw(
            "/device/app",
            {"action": "open", "params": {"index": index, "package": package}},
        )

    def app_close(self, index: int, package: str) -> dict:
        return self.raw(
            "/device/app",
            {"action": "close", "params": {"index": index, "package": package}},
        )

    def app_status(self, index: int, package: str) -> dict:
        return self.raw(
            "/device/app",
            {"action": "status", "params": {"index": index, "package": package}},
        )

    def shell(self, index: int, command: str) -> dict:
        return self.raw(
            "/device/cmd",
            {"action": "run", "params": {"index": index, "cmd": command}},
            timeout=300,
        )

    def tap(self, index: int, x: int, y: int) -> dict:
        return self.raw(
            "/device/input", {"params": {"index": index, "kind": "tap", "x": x, "y": y}}
        )

    def swipe(self, index: int, x1: int, y1: int, x2: int, y2: int, duration: int = 300) -> dict:
        return self.raw(
            "/device/input",
            {
                "params": {
                    "index": index,
                    "kind": "swipe",
                    "x1": x1,
                    "y1": y1,
                    "x2": x2,
                    "y2": y2,
                    "duration": duration,
                }
            },
        )

    def text(self, index: int, text: str) -> dict:
        return self.raw(
            "/device/input", {"params": {"index": index, "kind": "text", "text": text}}
        )

    def key(self, index: int, key: str) -> dict:
        return self.raw(
            "/device/input", {"params": {"index": index, "kind": "key", "key": key}}
        )

    def screenshot(self, index: int, path: str | None = None, base64: bool = False) -> dict:
        params = {"index": index, "base64": base64}
        if path:
            params["path"] = path
        return self.raw("/device/screen", {"params": params})

    def ui_dump(self, index: int, path: str | None = None) -> dict:
        params = {"index": index}
        if path:
            params["path"] = path
        return self.raw("/device/ui", {"params": params})

    def logcat(self, index: int, lines: int = 200) -> dict:
        return self.raw("/device/logcat", {"params": {"index": index, "lines": lines}})

    def push(self, index: int, local: str, remote: str) -> dict:
        return self.raw(
            "/device/file",
            {"params": {"index": index, "action": "push", "local": local, "remote": remote}},
            timeout=360,
        )

    def pull(self, index: int, remote: str, local: str) -> dict:
        return self.raw(
            "/device/file",
            {"params": {"index": index, "action": "pull", "remote": remote, "local": local}},
            timeout=360,
        )

    def hide(self) -> dict:
        return self.device("hide")

    def show(self) -> dict:
        return self.device("show_window")

    def config_get(self, index: int, key: str | None = None) -> dict:
        params = {"index": index}
        if key:
            params["key"] = key
        return self.device("config_get", **params)

    def config_set(self, index: int, setting: dict) -> dict:
        return self.device("config", index=index, setting=setting)

MuMuClient = Client
