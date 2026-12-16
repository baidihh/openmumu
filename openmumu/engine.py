from __future__ import annotations

import base64
import ctypes
import hashlib
import hmac
import json
import os
import plistlib
import re
import shutil
import signal
import socket
import subprocess
import tempfile
import time
from pathlib import Path

from . import config


class EnginePatchError(RuntimeError):
    pass


# MuMuEmulator 1.9.8 的账号认证绕过补丁。偏移均为 __TEXT 内的文件偏移
# （该版本 __TEXT vmaddr=0x100000000、fileoff=0）。只对精确匹配的原版
# 指令生效，避免 MuMu 升级后误改无关代码。
ORIGINAL_ENGINE_SHA256 = (
    "f4f36e1df5e8bdb9941049018ef07144ef4c3adf7c71a03b814dca81da3dc081"
)
ORIGINAL_ENGINE_SHA256_1106 = (
    "81d2611f1896db3d4cdb01921dfc9d676a8c83740af08dafa78852ced3757a93"
)
AUTH_PATCHES = (
    (0x139BFC, bytes.fromhex("61000054"), bytes.fromhex("03000014")),
    (0x13A51C, bytes.fromhex("80050054"), bytes.fromhex("1F2003D5")),
    (0x13A580, bytes.fromhex("61020054"), bytes.fromhex("1F2003D5")),
    (
        0x6CD184,
        bytes.fromhex("FC6FBCA9F65701A9"),
        bytes.fromhex("60008052C0035FD6"),
    ),
)
AUTH_PATCHES_1106 = (
    (0x148964, bytes.fromhex("61000054"), bytes.fromhex("03000014")),
    (0x1489D0, bytes.fromhex("E0179F1A"), bytes.fromhex("20008052")),
)
ENGINE_VERSIONS = {
    "1.9.8": {
        "sha256": ORIGINAL_ENGINE_SHA256,
        "patches": AUTH_PATCHES,
    },
    "1.10.6": {
        "sha256": ORIGINAL_ENGINE_SHA256_1106,
        "patches": AUTH_PATCHES_1106,
    },
}


def auth_patch_status(data: bytes, patches=AUTH_PATCHES) -> str:
    original = True
    patched = True
    for offset, old, new in patches:
        current = data[offset : offset + len(old)]
        original = original and current == old
        patched = patched and current[: len(new)] == new
    if original:
        return "original"
    if patched:
        return "patched"
    return "unknown"


def apply_auth_patch(
    data: bytes,
    expected_sha256: str | None = ORIGINAL_ENGINE_SHA256,
    patches=AUTH_PATCHES,
) -> bytes:
    status = auth_patch_status(data, patches)
    if status == "patched":
        return data
    if status != "original":
        raise EnginePatchError(
            "引擎指令与 1.9.8 认证补丁签名不匹配，拒绝修改（可能已升级或被其他补丁修改）"
        )
    if expected_sha256:
        actual = hashlib.sha256(data).hexdigest()
        if actual != expected_sha256:
            raise EnginePatchError(
                f"引擎 SHA256 与已验证的 1.9.8 不一致：{actual}"
            )
    result = bytearray(data)
    for offset, _old, new in patches:
        result[offset : offset + len(new)] = new
    return bytes(result)


def file_auth_patch_status(path: Path, patches=AUTH_PATCHES) -> str | None:
    try:
        return auth_patch_status(path.read_bytes(), patches)
    except OSError:
        return None


def engine_config_for_data_version(cfg: dict, app_version: str | None) -> dict:
    """返回与实例 data ROM 匹配的引擎配置（不修改全局 cfg）。"""
    version = str(app_version or "").strip()
    profiles = cfg.get("engines") if isinstance(cfg.get("engines"), dict) else {}
    profile = profiles.get(version)
    if not profile:
        return cfg
    selected = dict(cfg)
    for key in ("engine", "engine_app", "adb", "manager_app"):
        if profile.get(key):
            selected[key] = profile[key]
    selected["engine_version"] = version
    return selected


def data_app_version(index: int) -> str | None:
    from . import instances

    bundle = instances.bundle_for_index(index)
    if not bundle:
        return None
    data = config.read_json(bundle / "data.qcow2.json", {}) or {}
    value = data.get("app_version")
    return str(value) if value else None


def _plist_version(app: Path) -> str | None:
    try:
        with (app / "Contents/Info.plist").open("rb") as fh:
            return plistlib.load(fh).get("CFBundleShortVersionString")
    except (OSError, plistlib.InvalidFileException):
        return None


def find_original_engine_app(cfg: dict, version: str = "1.9.8") -> Path | None:
    explicit = cfg.get("source_engine_app")
    candidates = []
    if explicit:
        candidates.append(Path(explicit))
    current = Path(cfg["engine_app"])
    if current.name.endswith(".app"):
        candidates.append(current)
    engines_dir = config.HOME / "engines"
    candidates.extend(
        sorted(engines_dir.glob(f"MuMuPlayer-{version}*.app/Contents/MacOS/MuMuEmulator.app"))
    )
    if version == "1.10.6":
        candidates.append(
            Path("/Applications/MuMuPlayer.app/Contents/MacOS/MuMuEmulator.app")
        )
    seen = set()
    patches = ENGINE_VERSIONS[version]["patches"]
    for app in candidates:
        if app in seen:
            continue
        seen.add(app)
        binary = app / "Contents/MacOS/MuMuEmulator"
        if file_auth_patch_status(binary, patches) == "original":
            return app
    return None


def _extract_entitlements(app: Path, destination: Path) -> None:
    proc = subprocess.run(
        ["codesign", "-d", "--entitlements", ":-", str(app)],
        capture_output=True,
        timeout=30,
    )
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", "replace")[-500:]
        raise EnginePatchError(f"读取引擎 entitlements 失败：{detail}")
    try:
        plistlib.loads(proc.stdout)
    except plistlib.InvalidFileException as exc:
        raise EnginePatchError("引擎 entitlements 不是有效 plist") from exc
    destination.write_bytes(proc.stdout)


def codesign_adhoc(app: Path, entitlements: Path) -> None:
    proc = subprocess.run(
        [
            "codesign",
            "--force",
            "--deep",
            "--sign",
            "-",
            "--entitlements",
            str(entitlements),
            str(app),
        ],
        capture_output=True,
        timeout=300,
    )
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", "replace")[-1000:]
        raise EnginePatchError(f"引擎 ad-hoc 重签名失败：{detail}")


def prepare_open_engine(
    cfg: dict,
    source_app: Path | None = None,
    target_root: Path | None = None,
    sign_func=codesign_adhoc,
    entitlements_func=_extract_entitlements,
    expected_sha256: str | bool | None = True,
    version: str = "1.9.8",
) -> Path:
    """复制官方引擎，应用本地认证绕过补丁并重签名。

    成功后原地更新 cfg 的 engine_app/engine/adb；调用方负责持久化配置。
    """
    if version not in ENGINE_VERSIONS:
        raise EnginePatchError(f"没有 {version} 的认证补丁")
    if expected_sha256 is True:
        expected_sha256 = ENGINE_VERSIONS[version]["sha256"]
    elif expected_sha256 is False:
        expected_sha256 = None
    patches = ENGINE_VERSIONS[version]["patches"]
    target_root = Path(target_root or (config.HOME / "engines"))
    target = target_root / f"MuMuEmulator-{version}-open.app"
    target_binary = target / "Contents/MacOS/MuMuEmulator"
    if file_auth_patch_status(target_binary, patches) == "patched":
        cfg["engine_app"] = str(target)
        cfg["engine"] = str(target_binary)
        cfg["adb"] = str(target / "Contents/MacOS/tools/adb")
        return target
    if target.exists():
        raise EnginePatchError(f"目标引擎已存在但补丁状态未知：{target}")

    source_app = source_app or find_original_engine_app(cfg, version)
    if source_app is None:
        raise EnginePatchError(
            f"找不到未修改的 MuMuEmulator {version} 原版引擎；"
            "请保留对应 MuMuPlayer 副本或在 config.json 设置 source_engine_app"
        )
    source_binary = source_app / "Contents/MacOS/MuMuEmulator"
    source_version = _plist_version(source_app)
    if source_version not in (None, version):
        raise EnginePatchError(
            f"仅支持 MuMuEmulator {version} 的认证补丁，当前为 {source_version}"
        )
    try:
        original = source_binary.read_bytes()
        patched = apply_auth_patch(
            original, expected_sha256=expected_sha256, patches=patches
        )
    except OSError as exc:
        raise EnginePatchError(f"读取原版引擎失败：{source_binary}: {exc}") from exc

    target_root.mkdir(parents=True, exist_ok=True)
    entitlements = target_root / f"MuMuEmulator-{version}-open.entitlements.plist"
    cfg["engine_version"] = version
    entitlements_func(source_app, entitlements)
    staging = Path(tempfile.mkdtemp(prefix=".prepare-", dir=target_root))
    staged_app = staging / target.name
    try:
        shutil.copytree(source_app, staged_app, symlinks=True)
        (staged_app / "Contents/MacOS/MuMuEmulator").write_bytes(patched)
        sign_func(staged_app, entitlements)
        os.replace(staged_app, target)
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    finally:
        shutil.rmtree(staging, ignore_errors=True)

    cfg["engine_app"] = str(target)
    cfg["engine"] = str(target_binary)
    cfg["adb"] = str(target / "Contents/MacOS/tools/adb")
    for parent in source_app.parents:
        if parent.name.endswith(".app") and parent.name.startswith("MuMuPlayer"):
            cfg["manager_app"] = str(parent)
            break
    else:
        cfg.pop("manager_app", None)
    return target


def parse_engine_process_list(text: str) -> list[tuple[int, int]]:
    result = []
    for line in text.splitlines():
        match = re.match(r"^\s*(\d+)\s+(.*)$", line)
        if not match:
            continue
        pid = int(match.group(1))
        command = match.group(2)
        if "Contents/MacOS/MuMuEmulator" not in command:
            continue
        index_match = re.search(r"(?:^|\s)--index\s+(\d+)(?:\s|$)", command)
        if index_match:
            result.append((pid, int(index_match.group(1))))
    return result


class MachTimebaseInfo(ctypes.Structure):
    _fields_ = [("numer", ctypes.c_uint32), ("denom", ctypes.c_uint32)]


def uptime_ns() -> int:
    """与 Swift DispatchTime.uptimeNanoseconds 对齐的单调时钟。"""
    clock = getattr(time, "CLOCK_UPTIME_RAW", None)
    if clock is not None:
        return time.clock_gettime_ns(clock)
    libc = ctypes.CDLL(None)
    libc.mach_absolute_time.restype = ctypes.c_uint64
    info = MachTimebaseInfo()
    libc.mach_timebase_info(ctypes.byref(info))
    return int(libc.mach_absolute_time()) * info.numer // info.denom


def token_for_base(cfg: dict, base: int) -> str:
    """按指定 base 生成 MuMuEmulator --a 参数（测试用）。"""
    key = config.token_key(cfg).encode("ascii")
    msg = base64.b64encode(str(base).encode("ascii"))
    sign = hmac.new(key, msg, hashlib.sha256).hexdigest()
    payload = json.dumps({"base": base, "sign": sign}, separators=(",", ":"))
    return base64.b64encode(payload.encode("utf-8")).decode("ascii")


def mint_token(cfg: dict) -> str:
    """生成 MuMuEmulator --a 参数。

    逆向自 1.9.8：
        base = uptimeNanoseconds
        msg  = base64(str(base))
        sign = HMAC-SHA256(MD5(IOPlatformUUID + "qe82"), msg)
        token = base64(json({"base": base, "sign": sign}))
    """
    return token_for_base(cfg, uptime_ns())


def engine_version(cfg: dict) -> str:
    plist = Path(cfg["engine_app"]) / "Contents/Info.plist"
    try:
        with plist.open("rb") as fh:
            return str(plistlib.load(fh).get("CFBundleShortVersionString", "unknown"))
    except Exception:
        return "unknown"


def _engine_processes() -> list[tuple[int, int]]:
    try:
        output = subprocess.check_output(
            ["ps", "-axo", "pid=,command="], text=True, timeout=5
        )
    except subprocess.SubprocessError:
        return []
    return parse_engine_process_list(output)


def engine_pids() -> list[int]:
    return [pid for pid, _index in _engine_processes()]


def find_pid(index: int) -> int | None:
    for pid, engine_index in _engine_processes():
        if engine_index == index:
            return pid
    return None


def mumu_player_pids() -> list[int]:
    pids = []
    for name in ("MuMuPlayer", "MuMuInstaller"):
        try:
            out = subprocess.check_output(["pgrep", "-x", name], text=True, timeout=5)
            pids.extend(int(x) for x in out.split() if x.isdigit())
        except subprocess.SubprocessError:
            pass
    return pids


def pid_alive(pid: int | None) -> bool:
    if not pid:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _listening_ports(pid: int) -> set[int]:
    try:
        proc = subprocess.run(
            ["lsof", "-nP", "-p", str(pid), "-iTCP", "-sTCP:LISTEN", "-Fn"],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except subprocess.SubprocessError:
        return set()
    ports: set[int] = set()
    for line in proc.stdout.splitlines():
        if not line.startswith("n") or ":" not in line:
            continue
        port_text = line.rsplit(":", 1)[1]
        if port_text.isdigit():
            ports.add(int(port_text))
    return ports


def select_owned_adb_port(
    owned: set[int],
    requested: int,
    configured: int | None,
    ignore: set[int],
) -> int | None:
    """只接受当前引擎进程监听的 ADB 端口，避免误连其他实例。"""
    ignored = set(ignore)
    candidates = []
    for port in (configured, requested):
        if port and port not in candidates:
            candidates.append(port)
    candidates.extend(
        port
        for port in owned
        if requested + 1 <= port < requested + 32 and port not in candidates
    )
    for port in candidates:
        if port in ignored or port < 16384 or port > 32767:
            continue
        if port in (configured, requested) and port in owned:
            return port
        if port not in (configured, requested) and requested + 1 <= port < requested + 32:
            if port in owned:
                return port
    return None


def launch(
    cfg: dict,
    index: int,
    adb_port: int,
    api_port: int,
    surface_id: int,
    log_file: Path,
    ignore_ports: set[int] | None = None,
    timeout: float = 40.0,
) -> tuple[subprocess.Popen, int]:
    engine = Path(cfg["engine"])
    if not engine.exists():
        raise RuntimeError(f"找不到模拟器引擎：{engine}")
    token = mint_token(cfg)
    args = [
        str(engine),
        "--index",
        str(index),
        "--thumbnail_surface",
        str(surface_id),
        "--user_id",
        str(cfg.get("user_id") or "openmumu"),
        "--a",
        token,
        "--sp",
        str(api_port),
    ]
    env = os.environ.copy()
    if cfg.get("offline", True):
        dead = "http://127.0.0.1:9"
        for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
            env[key] = dead
        env["NO_PROXY"] = "127.0.0.1,localhost"
        env["no_proxy"] = "127.0.0.1,localhost"
    env["OPENMUMU"] = "1"
    log_file.parent.mkdir(parents=True, exist_ok=True)
    log = log_file.open("ab")
    proc = subprocess.Popen(
        args,
        stdout=log,
        stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL,
        start_new_session=True,
        env=env,
    )
    ignore = set(ignore_ports or ())
    ignore.update({api_port, 5555})
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc.poll() is not None:
            break
        owned = _listening_ports(proc.pid)
        candidate = select_owned_adb_port(owned, adb_port, adb_port, ignore)
        if candidate is not None:
            try:
                with socket.create_connection(("127.0.0.1", candidate), timeout=0.3):
                    return proc, candidate
            except OSError:
                pass
        time.sleep(0.25)
    stop(proc.pid, adb_port, cfg)
    tail = tail_text(log_file, 40)
    raise RuntimeError(f"引擎启动失败（adb 端口 {adb_port} 未就绪）\n{tail}\n提示：若 MuMuPlayer 刚升级，启动 token 算法可能已变化")


def tail_text(path: Path, lines: int = 40) -> str:
    try:
        data = path.read_bytes()
    except OSError:
        return ""
    chunks = data.splitlines()[-lines:]
    return "\n".join(chunk.decode("utf-8", "replace") for chunk in chunks)


def stop(pid: int, adb_port: int | None, cfg: dict, timeout: float = 25.0) -> None:
    if not pid_alive(pid):
        return
    if adb_port:
        adb = cfg.get("adb")
        if adb and Path(adb).exists():
            try:
                subprocess.run(
                    [adb, "-s", f"127.0.0.1:{adb_port}", "shell", "reboot", "-p"],
                    capture_output=True,
                    timeout=5,
                )
            except (subprocess.SubprocessError, OSError):
                pass
    deadline = time.time() + timeout
    while time.time() < deadline:
        if not pid_alive(pid):
            return
        time.sleep(0.3)
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        return
    deadline = time.time() + 5
    while time.time() < deadline:
        if not pid_alive(pid):
            return
        time.sleep(0.2)
    try:
        os.kill(pid, signal.SIGKILL)
    except OSError:
        pass


def set_visible(pid: int, visible: bool) -> None:
    if not pid_alive(pid):
        return
    if visible:
        # 仅 set visible:true 不会把窗口带到前台；在多窗口/全屏应用覆盖时，
        # 用户看到的是“模拟器仍在运行但点击无效”。
        script = (
            'tell application "System Events" to tell '
            f'(first process whose unix id is {int(pid)})\n'
            "set visible to true\nset frontmost to true\n"
            "end tell"
        )
    else:
        script = (
            'tell application "System Events" to set visible of '
            f'(first process whose unix id is {int(pid)}) to false'
        )
    subprocess.run(["osascript", "-e", script], capture_output=True, timeout=10)
