from __future__ import annotations

import hashlib
import json
import platform
import plistlib
import struct
import threading
import time
from pathlib import Path

from . import config, instances

CAPABILITIES = [
    "launch",
    "boot",
    "adb",
    "display",
    "shell",
    "screenshot",
    "ui",
    "input",
    "install",
    "logcat",
    "file",
    "multi_instance",
    "create",
    "clone",
    "delete",
    "hide",
    "config",
]
CORE_CAPABILITIES = ["launch", "boot", "adb", "display", "screenshot", "ui", "input"]
REQUIRED_VM_KEYS = {
    "vmName",
    "adbPort",
    "androidPort",
    "frontendPort",
    "vmCpuCount",
    "vmMemoryOfMB",
    "phonePropBrand",
    "framebufferWidth",
    "framebufferHeight",
}

MANIFEST_PATH = Path(__file__).with_name("compat_data.json")
STATE_PATH = config.HOME / "compat-state.json"
_LOCK = threading.RLock()
_HASH_CACHE: dict[tuple[str, int, int], str] = {}


def load_manifest() -> dict:
    try:
        return json.loads(MANIFEST_PATH.read_text())
    except (OSError, json.JSONDecodeError):
        return {"schema": 1, "versions": {}, "policy": {}}


def _plist_version(path: Path | None) -> str | None:
    if not path or not path.exists():
        return None
    try:
        with path.open("rb") as fh:
            return plistlib.load(fh).get("CFBundleShortVersionString")
    except Exception:
        return None


def _sha256(path: Path | None) -> str | None:
    if not path or not path.exists():
        return None
    try:
        stat = path.stat()
        cache_key = (str(path), stat.st_mtime_ns, stat.st_size)
        if cache_key in _HASH_CACHE:
            return _HASH_CACHE[cache_key]
        digest = hashlib.sha256()
        with path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                digest.update(chunk)
        value = digest.hexdigest()
        _HASH_CACHE[cache_key] = value
        return value
    except OSError:
        return None


def text_section_sha256(path: Path | None) -> str | None:
    """读取 Mach-O arm64 的 __TEXT,__text 并计算哈希。

    重签名会改变文件尾部和 CodeDirectory，但不会改变 __text；该哈希用于
    稳定识别“同一版本 + 同一组指令补丁”。
    """
    if not path or not path.exists():
        return None
    try:
        with path.open("rb") as fh:
            header = fh.read(32)
            if len(header) < 32:
                return None
            magic, _cputype, _cpusubtype, _filetype, ncmds, sizeofcmds, _flags, _reserved = (
                struct.unpack("<IiiIIIII", header)
            )
            if magic == 0xCAFEBABE:
                return None
            if magic != 0xFEEDFACF:
                return None
            commands = fh.read(sizeofcmds)
            if len(commands) != sizeofcmds:
                return None
        offset = 0
        for _ in range(ncmds):
            if offset + 8 > len(commands):
                return None
            cmd, cmdsize = struct.unpack_from("<II", commands, offset)
            if cmdsize < 8 or offset + cmdsize > len(commands):
                return None
            if cmd == 0x19 and cmdsize >= 72:  # LC_SEGMENT_64
                segname = commands[offset + 8 : offset + 24].split(b"\0", 1)[0]
                nsects = struct.unpack_from("<I", commands, offset + 64)[0]
                section_offset = offset + 72
                if segname == b"__TEXT":
                    for section_index in range(nsects):
                        start = section_offset + section_index * 80
                        if start + 80 > offset + cmdsize:
                            break
                        sectname = commands[start : start + 16].split(b"\0", 1)[0]
                        if sectname != b"__text":
                            continue
                        size = struct.unpack_from("<Q", commands, start + 40)[0]
                        fileoff = struct.unpack_from("<I", commands, start + 48)[0]
                        digest = hashlib.sha256()
                        with path.open("rb") as fh:
                            fh.seek(fileoff)
                            remaining = size
                            while remaining:
                                chunk = fh.read(min(1 << 20, remaining))
                                if not chunk:
                                    return None
                                digest.update(chunk)
                                remaining -= len(chunk)
                        return digest.hexdigest()
            offset += cmdsize
    except (OSError, struct.error):
        return None
    return None


def _vm_schema(indexes: dict[int, Path]) -> tuple[bool | None, list[str], int]:
    if not indexes:
        return None, [], 0
    index = sorted(indexes)[0]
    vm = instances.load_vm(index)
    if vm is None:
        return False, ["vm.json 不可读"], len(indexes)
    missing = sorted(REQUIRED_VM_KEYS - set(vm.keys()))
    return not missing, missing, len(indexes)


def fingerprint(cfg: dict | None = None) -> dict:
    cfg = cfg or config.load_config()
    engine_path = Path(cfg["engine"])
    engine_app = Path(cfg["engine_app"])
    manager_app = Path(cfg["manager_app"]) if cfg.get("manager_app") else None
    if manager_app and not manager_app.name.endswith(".app"):
        for parent in manager_app.parents:
            if parent.name.endswith(".app"):
                manager_app = parent
                break
    if manager_app is None:
        for parent in engine_path.parents:
            if parent.name.endswith(".app") and parent.name.startswith("MuMuPlayer"):
                manager_app = parent
                break
    manager_path = manager_app / "Contents/MacOS/MuMuPlayer" if manager_app else None
    version = _plist_version(manager_app / "Contents/Info.plist" if manager_app else None)
    engine_version = _plist_version(engine_app / "Contents/Info.plist")
    if not version and engine_version:
        version = engine_version
    resources = engine_app / "Contents/Resources/vms.bundle/Contents/Resources"
    required = [
        resources / "system.qcow2",
        resources / "data.qcow2.gz",
        engine_app / "Contents/MacOS/qemu/libqemu-aarch64-softmmu.dylib",
        engine_app / "Contents/MacOS/tools/adb",
    ]
    missing = [str(path) for path in required if not path.exists()]
    indexes = instances.discover()
    schema_ok, schema_missing, count = _vm_schema(indexes)
    try:
        key = config.token_key(cfg)
        key_ready = True
        key_id = hashlib.sha256(key.encode()).hexdigest()[:12]
    except Exception:
        key_ready = False
        key_id = None
    try:
        uuid_ready = bool(config.platform_uuid())
    except Exception:
        uuid_ready = False
    manager_hash = _sha256(manager_path)
    engine_hash = _sha256(engine_path)
    engine_text_hash = text_section_sha256(engine_path)
    profile_seed = "|".join(
        [
            str(version),
            str(engine_version),
            str(manager_hash),
            str(engine_text_hash or engine_hash),
            str(cfg.get("token_salt", "qe82")),
            str(key_id),
        ]
    )
    result = {
        "profile_id": hashlib.sha256(profile_seed.encode()).hexdigest()[:16],
        "mumu_version": version,
        "engine_version": engine_version,
        "engine_path": str(engine_path),
        "manager_path": str(manager_path) if manager_path else None,
        "engine_exists": engine_path.exists(),
        "manager_exists": manager_path.exists() if manager_path else False,
        "engine_sha256": engine_hash,
        "engine_text_sha256": engine_text_hash,
        "manager_sha256": manager_hash,
        "arch": platform.machine(),
        "macos": platform.mac_ver()[0] or platform.release(),
        "resources_ok": not missing,
        "missing_resources": missing,
        "token_salt": cfg.get("token_salt", "qe82"),
        "token_key_ready": key_ready,
        "token_key_id": key_id,
        "platform_uuid_ready": uuid_ready,
        "vm_schema_ok": schema_ok,
        "vm_schema_missing": schema_missing,
        "instances_count": count,
    }
    return result


def load_state() -> dict:
    data = config.read_json(STATE_PATH, {}) or {}
    if not isinstance(data.get("profiles"), dict):
        data["profiles"] = {}
    return data


def save_state(state: dict) -> None:
    config.write_json(STATE_PATH, state)


def _profile(state: dict, fp: dict) -> dict:
    profile = state["profiles"].setdefault(
        fp["profile_id"],
        {
            "created_at": time.time(),
            "capabilities": {},
            "unknown_endpoints": [],
            "last_launch": None,
            "probed_at": None,
        },
    )
    profile["fingerprint"] = {
        key: fp.get(key)
        for key in (
            "mumu_version",
            "engine_version",
            "manager_sha256",
            "engine_sha256",
            "engine_text_sha256",
            "token_salt",
            "token_key_id",
        )
    }
    profile["updated_at"] = time.time()
    return profile


def record_capability(fp: dict, name: str, ok: bool, detail: str | None = None) -> None:
    if name not in CAPABILITIES:
        return
    with _LOCK:
        state = load_state()
        profile = _profile(state, fp)
        profile["capabilities"][name] = {
            "ok": bool(ok),
            "detail": str(detail)[:500] if detail else None,
            "at": time.time(),
        }
        save_state(state)


def record_unknown_endpoint(fp: dict, path: str) -> None:
    with _LOCK:
        state = load_state()
        profile = _profile(state, fp)
        endpoints = profile.setdefault("unknown_endpoints", [])
        if path not in endpoints and len(endpoints) < 50:
            endpoints.append(path)
            save_state(state)


def record_launch(fp: dict, ok: bool, detail: str | None = None) -> None:
    with _LOCK:
        state = load_state()
        profile = _profile(state, fp)
        profile["last_launch"] = {
            "ok": bool(ok),
            "detail": str(detail)[:1000] if detail else None,
            "at": time.time(),
        }
        profile["capabilities"]["launch"] = {
            "ok": bool(ok),
            "detail": str(detail)[:500] if detail else None,
            "at": time.time(),
        }
        save_state(state)


def record_probe(fp: dict, results: dict, index: int) -> None:
    with _LOCK:
        state = load_state()
        profile = _profile(state, fp)
        caps = profile.setdefault("capabilities", {})
        failures = {}
        for name, value in results.items():
            if name not in CAPABILITIES:
                continue
            if isinstance(value, dict):
                ok = bool(value.get("ok"))
                detail = value.get("detail")
            else:
                ok = bool(value)
                detail = None
            caps[name] = {"ok": ok, "detail": detail, "at": time.time()}
            if not ok:
                failures[name] = detail or "failed"
        profile["probed_at"] = time.time()
        profile["probe_index"] = index
        profile["probe_failures"] = failures
        profile["unknown_endpoints"] = profile.get("unknown_endpoints", [])
        save_state(state)


def _cap_ok(value) -> bool | None:
    if isinstance(value, dict):
        return bool(value.get("ok"))
    if isinstance(value, bool):
        return value
    return None


def evaluate(fp: dict, manifest: dict | None = None, state: dict | None = None) -> dict:
    manifest = manifest or load_manifest()
    state = state or load_state()
    entry = manifest.get("versions", {}).get(fp.get("mumu_version") or "")
    profile = state.get("profiles", {}).get(fp["profile_id"], {})
    caps = profile.get("capabilities", {})
    reasons: list[str] = []
    level = "unverified"

    if not fp.get("engine_exists"):
        level = "incompatible"
        reasons.append("找不到 MuMuEmulator 引擎")
    elif not fp.get("resources_ok"):
        level = "incompatible"
        reasons.append("缺少引擎资源：" + ", ".join(fp.get("missing_resources", [])[:3]))
    elif fp.get("arch") != "arm64":
        level = "incompatible"
        reasons.append(f"当前架构 {fp.get('arch')}，仅支持 Apple Silicon arm64")
    elif entry and entry.get("status") == "incompatible":
        level = "incompatible"
        reasons.append(entry.get("notes") or "该版本被标记为不兼容")
    elif entry:
        level = "verified"
        text_hash = fp.get("engine_text_sha256")
        patched_hash = entry.get("engine_text_sha256_patched")
        original_hash = entry.get("engine_text_sha256_original")
        if patched_hash and text_hash and text_hash == patched_hash:
            pass
        elif original_hash and text_hash == original_hash:
            level = "compatible"
            reasons.append("引擎尚未应用本地认证补丁，请运行 mumuctl setup")
        elif entry.get("engine_sha256") and fp.get("engine_sha256") != entry["engine_sha256"]:
            level = "compatible"
            reasons.append("引擎哈希与清单不完全一致")
        if (
            entry.get("manager_sha256")
            and fp.get("manager_exists")
            and fp.get("manager_sha256") != entry["manager_sha256"]
        ):
            level = "compatible"
            reasons.append("MuMuPlayer 哈希与清单不完全一致")
    else:
        reasons.append(
            f"MuMuPlayer 版本 {fp.get('mumu_version') or '未知'} 不在已验证清单中"
        )

    probed = profile.get("probed_at")
    if probed:
        failed_core = [
            name for name in CORE_CAPABILITIES if _cap_ok(caps.get(name)) is False
        ]
        if failed_core and level != "incompatible":
            level = "partial"
            reasons.append("探针失败：" + ", ".join(failed_core))
        elif level == "unverified" and not failed_core:
            level = "compatible"
            reasons.append("未验证版本，但核心探针通过")
    launch = profile.get("last_launch") or {}
    if launch.get("ok") is False:
        reasons.append("上次启动失败：" + str(launch.get("detail") or "未知原因"))

    capability_view = {}
    for name in CAPABILITIES:
        value = _cap_ok(caps.get(name))
        if value is not None:
            capability_view[name] = value
        elif entry and name in entry.get("capabilities", []):
            capability_view[name] = "supported"
        else:
            capability_view[name] = "untested"

    remediation = []
    if level == "incompatible":
        remediation.append("确认 MuMuPlayer 已正确安装，且版本/资源完整；运行 mumuctl doctor --json")
    elif level in ("unverified", "partial"):
        remediation.append("运行 mumuctl probe 1 做一次真实启动探针")
        remediation.append("若 token 失败，检查 config.json 的 token_salt 或回退到已验证版本 1.9.8")
    elif level == "compatible":
        remediation.append("核心功能探针通过；建议把 doctor --json 提交到 issue 以便加入兼容清单")

    return {
        "level": level,
        "reasons": reasons,
        "remediation": remediation,
        "capabilities": capability_view,
        "unknown_endpoints": profile.get("unknown_endpoints", []),
        "last_probe": {
            "at": probed,
            "index": profile.get("probe_index"),
            "failures": profile.get("probe_failures", {}),
        },
        "last_launch": launch,
        "fingerprint": {
            key: fp.get(key)
            for key in (
                "mumu_version",
                "engine_version",
                "engine_sha256",
                "engine_text_sha256",
                "manager_sha256",
                "arch",
                "macos",
                "token_salt",
                "token_key_ready",
                "platform_uuid_ready",
                "vm_schema_ok",
                "vm_schema_missing",
                "resources_ok",
                "instances_count",
                "profile_id",
            )
        },
        "verified_version": entry.get("notes") if entry else None,
    }


def known_engine_api(manifest: dict | None = None) -> set[str]:
    manifest = manifest or load_manifest()
    paths = set()
    for entry in manifest.get("versions", {}).values():
        paths.update(entry.get("engine_api", []))
    return paths


def is_known_engine_api(path: str, manifest: dict | None = None) -> bool:
    return path in known_engine_api(manifest)


def summary_line(ev: dict) -> str:
    version = ev.get("fingerprint", {}).get("mumu_version") or "未知版本"
    first = ev.get("reasons", [""])[0] if ev.get("reasons") else ""
    return f"兼容性 {ev.get('level')}（MuMu {version}）" + (f"：{first}" if first else "")


def cap_symbol(value) -> str:
    if value is True:
        return "ok"
    if value is False:
        return "FAIL"
    if value == "supported":
        return "supported"
    return "untested"
