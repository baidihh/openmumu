from __future__ import annotations

import hashlib
import json
import os
import plistlib
import re
import socket
import subprocess
from pathlib import Path

MUMU_SUPPORT = Path.home() / "Library/Application Support/com.netease.mumu.nemux"
MUMU_BUNDLES = MUMU_SUPPORT / "bundles"
MUMU_VMS = MUMU_SUPPORT / "vms"
MUMU_COMMON = MUMU_SUPPORT / "setting/common.json"

HOME = Path.home() / "Library/Application Support/OpenMuMu"
CONFIG_PATH = HOME / "config.json"
DAEMON_PATH = HOME / "daemon.json"
LOG_DIR = HOME / "logs"
BIN_DIR = HOME / "bin"

DEFAULT_ENGINE = Path(
    "/Applications/MuMuPlayer.app/Contents/MacOS/MuMuEmulator.app/Contents/MacOS/MuMuEmulator"
)
DEFAULT_ENGINE_APP = DEFAULT_ENGINE.parents[2]

DEFAULT_CONFIG = {
    "engine": str(DEFAULT_ENGINE),
    "adb": str(DEFAULT_ENGINE_APP / "Contents/MacOS/tools/adb"),
    "engine_app": str(DEFAULT_ENGINE_APP),
    "control_port": 21000,
    "engine_api_port": 20000,
    "token_salt": "qe82",
    "token_key": None,
    "thumbnail_width": 320,
    "thumbnail_height": 180,
    "user_id": "openmumu",
    "offline": True,
    "default_cpu": 4,
    "default_memory_mb": 5120,
}


def ensure_dirs() -> None:
    HOME.mkdir(parents=True, exist_ok=True)
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    BIN_DIR.mkdir(parents=True, exist_ok=True)


def load_config() -> dict:
    ensure_dirs()
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG_PATH.exists():
        try:
            cfg.update(json.loads(CONFIG_PATH.read_text()))
        except (json.JSONDecodeError, OSError):
            pass
    cfg["engine"] = os.path.expanduser(str(cfg["engine"]))
    cfg["adb"] = os.path.expanduser(str(cfg["adb"]))
    cfg["engine_app"] = os.path.expanduser(str(cfg["engine_app"]))
    return cfg


def save_config(cfg: dict) -> None:
    ensure_dirs()
    CONFIG_PATH.write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n")


def _walk_plist(obj):
    if isinstance(obj, dict):
        if obj.get("IOPlatformUUID"):
            return obj["IOPlatformUUID"]
        for value in obj.values():
            found = _walk_plist(value)
            if found:
                return found
    elif isinstance(obj, list):
        for value in obj:
            found = _walk_plist(value)
            if found:
                return found
    return None


def platform_uuid() -> str:
    """读取本机 IOPlatformUUID（token 密钥的派生因子）。"""
    try:
        raw = subprocess.check_output(
            ["ioreg", "-a", "-d1", "-c", "IOPlatformExpertDevice"], timeout=10
        )
        uuid = _walk_plist(plistlib.loads(raw))
        if uuid:
            return str(uuid).strip().upper()
    except Exception:
        pass
    try:
        text = subprocess.check_output(
            ["ioreg", "-rd1", "-c", "IOPlatformExpertDevice"], timeout=10, text=True
        )
        match = re.search(r'"IOPlatformUUID"\s*=\s*"([^"]+)"', text)
        if match:
            return match.group(1).strip().upper()
    except Exception:
        pass
    raise RuntimeError("无法读取 IOPlatformUUID；请在配置中显式设置 token_key")


def token_key(cfg: dict) -> str:
    """MuMuPlayer 1.9.x 的本地启动 token 密钥。

    算法（逆向自 MuMuPlayer 1.9.8）：
        MD5(IOPlatformUUID + "qe82") 的小写十六进制串
    """
    if cfg.get("token_key"):
        return str(cfg["token_key"])
    seed = platform_uuid() + str(cfg.get("token_salt", "qe82"))
    return hashlib.md5(seed.encode("utf-8")).hexdigest()


def port_is_free(port: int, host: str = "127.0.0.1", reuse: bool = False) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        if reuse:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind((host, port))
            return True
        except OSError:
            return False


def free_port(preferred: int, host: str = "127.0.0.1", reuse: bool = True) -> int:
    if port_is_free(preferred, host, reuse=reuse):
        return preferred
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((host, 0))
        return int(sock.getsockname()[1])


def read_json(path: Path, default=None):
    try:
        return json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return default


def write_json(path: Path, data) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
    tmp.replace(path)
