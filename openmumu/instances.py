from __future__ import annotations

import gzip
import json
import os
import re
import shutil
import subprocess
import time
from copy import deepcopy
from pathlib import Path

from . import config, engine

BUNDLE_RE = re.compile(r"^mumu_(\d+)_(\d{8}_\d{6})\.mad$")


def _parse_links(value: str) -> list[tuple[int, int]]:
    links = []
    for part in str(value or "").split(","):
        part = part.strip()
        if not part or "-" not in part:
            continue
        left, right = part.split("-", 1)
        if left.isdigit() and right.isdigit():
            links.append((int(left), int(right)))
    return links


def read_common() -> dict:
    if config.MUMU_COMMON.exists():
        try:
            return json.loads(config.MUMU_COMMON.read_text())
        except (OSError, json.JSONDecodeError):
            pass
    return {"managerPort": 20000, "remotePort": 21000, "managerListIndexs": ""}


def write_common(data: dict) -> None:
    config.MUMU_COMMON.parent.mkdir(parents=True, exist_ok=True)
    config.write_json(config.MUMU_COMMON, data)


def discover() -> dict[int, Path]:
    found: dict[int, Path] = {}
    if config.MUMU_VMS.exists():
        for entry in config.MUMU_VMS.iterdir():
            if not entry.name.isdigit():
                continue
            target = entry.resolve()
            if target.exists():
                found[int(entry.name)] = target
    if config.MUMU_BUNDLES.exists():
        for bundle in config.MUMU_BUNDLES.glob("mumu_*_*.mad"):
            match = BUNDLE_RE.match(bundle.name)
            if not match:
                continue
            index = int(match.group(1))
            found.setdefault(index, bundle)
    return dict(sorted(found.items()))


def bundle_for_index(index: int) -> Path | None:
    link = config.MUMU_VMS / str(index)
    if link.is_symlink():
        target = link.resolve()
        if target.exists():
            return target
    candidates = []
    if config.MUMU_BUNDLES.exists():
        for bundle in config.MUMU_BUNDLES.glob(f"mumu_{index}_*.mad"):
            if bundle.is_dir():
                candidates.append(bundle)
    if not candidates:
        return None
    return max(candidates, key=lambda p: p.stat().st_mtime)


def ensure_links(manager_port: int | None = None, remote_port: int | None = None) -> dict[int, Path]:
    """补齐 vms/<index> 软链与 common.json 的索引表。"""
    config.MUMU_VMS.mkdir(parents=True, exist_ok=True)
    config.MUMU_BUNDLES.mkdir(parents=True, exist_ok=True)
    instances = discover()
    for index, bundle in instances.items():
        link = config.MUMU_VMS / str(index)
        if link.is_symlink() and link.resolve() == bundle:
            continue
        if link.is_symlink() or link.exists():
            try:
                link.unlink()
            except OSError:
                pass
        os.symlink(bundle, link)
    common = read_common()
    wanted = ",".join(f"{index}-{index}" for index in sorted(instances))
    changed = False
    if common.get("managerListIndexs") != wanted:
        common["managerListIndexs"] = wanted
        changed = True
    if manager_port is not None and int(common.get("managerPort", -1)) != int(manager_port):
        common["managerPort"] = int(manager_port)
        changed = True
    if remote_port is not None and int(common.get("remotePort", -1)) != int(remote_port):
        common["remotePort"] = int(remote_port)
        changed = True
    if changed:
        write_common(common)
    return instances


def load_vm(index: int) -> dict | None:
    bundle = bundle_for_index(index)
    if not bundle:
        return None
    path = bundle / "setting/vm.json"
    try:
        return json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return None


def save_vm(index: int, vm: dict) -> None:
    bundle = bundle_for_index(index)
    if not bundle:
        raise RuntimeError(f"实例 {index} 不存在")
    path = bundle / "setting/vm.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    config.write_json(path, vm)


def template_bundle() -> Path | None:
    instances = discover()
    if not instances:
        return None
    return instances[sorted(instances)[0]]


def _template_vm() -> dict:
    bundle = template_bundle()
    if bundle:
        try:
            return json.loads((bundle / "setting/vm.json").read_text())
        except (OSError, json.JSONDecodeError):
            pass
    return {
        "vmName": "我的安卓",
        "adbPort": 16384,
        "androidPort": 17408,
        "frontendPort": 18432,
        "autoFullScreenFirstLaunch": False,
        "autoLaunchWhenOverlayDownloadFinish": False,
        "cleanDisk": "",
        "customAdbPort": 0,
        "deviceOrientation": 1,
        "displayCutout": 0,
        "dynamicFpsEnable": False,
        "dynamicFpsLimitToLow": 15,
        "fpsShowEnable": True,
        "framebufferDPI": 480,
        "framebufferHeight": 1440,
        "framebufferWidth": 2560,
        "gpuFastMathEnable": False,
        "gpuPropModel": "Adreno (TM) 640",
        "gpuPropType": 1,
        "inputMouseAccelerateEx": False,
        "inputMouseSensitivityX": 1,
        "inputMouseSensitivityY": 1,
        "macAddress": "92:79:16:57:58:00",
        "maxFpsLimit": -1,
        "mutedWhenMinWindow": False,
        "performanceType": 1,
        "phonePropBrand": "Redmi",
        "phonePropIMEI": "868597054519851",
        "phonePropMiit": "23078RKD5C",
        "phonePropModel": "K60 Ultra",
        "renderQualityEnable": False,
        "resolutionType": 1,
        "simulationProps": "null",
        "skipPCGameExitShell": False,
        "systemFilePermissionType": 0,
        "vibrationAmplitude": 0.6,
        "vibrationDurationOffset": 0,
        "vibrationDurationRadio": 0.8,
        "vmCpuCount": 4,
        "vmDeviceType": 0,
        "vmMemoryOfMB": 5120,
        "vmRootEnable": False,
        "windowAutoRotationEnable": True,
    }


def used_ports() -> set[int]:
    used = set()
    for index in discover():
        vm = load_vm(index) or {}
        for key in ("adbPort", "androidPort", "frontendPort"):
            value = vm.get(key)
            if isinstance(value, int):
                used.add(value)
    return used


def ports_for_index(index: int, used: set[int] | None = None) -> dict:
    used = set(used or ())
    extra = 0
    for _ in range(200):
        step = index * 32 + extra
        ports = {
            "adbPort": 16384 + step,
            "androidPort": 17408 + step,
            "frontendPort": 18432 + step,
        }
        if any(port in used for port in ports.values()):
            extra += 32
            continue
        if all(config.port_is_free(port) for port in ports.values()):
            return ports
        extra += 32
    raise RuntimeError("无法分配空闲端口")


def mac_for_index(index: int) -> str:
    if index < 256:
        return f"92:79:16:57:58:{index:02x}"
    return f"92:79:16:57:{index // 256:02x}:{index % 256:02x}"


def _app_version(cfg: dict) -> str:
    return engine.engine_version(cfg)


def _write_meta(bundle: Path, cfg: dict) -> None:
    version = _app_version(cfg)
    config.write_json(bundle / "config.json", {"app_version": version})
    config.write_json(bundle / "data.qcow2.json", {"app_version": version})


def _extract_pristine_data(cfg: dict, destination: Path) -> None:
    gz = (
        Path(cfg["engine_app"])
        / "Contents/Resources/vms.bundle/Contents/Resources/data.qcow2.gz"
    )
    if not gz.exists():
        raise RuntimeError(f"缺少模板镜像：{gz}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    staging = destination.parent / f".extract-{os.getpid()}"
    staging.mkdir(parents=True, exist_ok=True)
    try:
        tar_file = staging / "data.tar"
        with gzip.open(gz, "rb") as compressed, tar_file.open("wb") as out:
            shutil.copyfileobj(compressed, out, 1 << 20)
        proc = subprocess.run(
            ["tar", "-xf", str(tar_file), "-C", str(staging), "data.qcow2"],
            capture_output=True,
            text=True,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"解包模板镜像失败：{proc.stderr.strip()}")
        source = staging / "data.qcow2"
        if not source.exists() or source.stat().st_size < 1024 * 1024:
            raise RuntimeError("模板镜像中没有有效的 data.qcow2")
        source.replace(destination)
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def _copy_template_key(template: Path | None, bundle: Path) -> None:
    target = bundle / ".mad-key"
    if template and (template / ".mad-key").exists():
        shutil.copy2(template / ".mad-key", target)
    else:
        target.write_bytes(os.urandom(128))


def _init_bundle_dirs(bundle: Path) -> None:
    (bundle / "private_shared/AppIcon").mkdir(parents=True, exist_ok=True)
    (bundle / "private_shared/keymap_config").mkdir(parents=True, exist_ok=True)
    (bundle / "logs").mkdir(parents=True, exist_ok=True)
    (bundle / "setting").mkdir(parents=True, exist_ok=True)
    (bundle / ".local-data").touch()


def _new_bundle_path(index: int) -> Path:
    stamp = time.strftime("%Y%m%d_%H%M%S")
    return config.MUMU_BUNDLES / f"mumu_{index}_{stamp}.mad"


def create_instance(cfg: dict, name: str | None = None, preset: str = "phone") -> dict:
    config.MUMU_BUNDLES.mkdir(parents=True, exist_ok=True)
    index = max(discover().keys(), default=-1) + 1
    bundle = _new_bundle_path(index)
    vm = deepcopy(_template_vm())
    ports = ports_for_index(index, used_ports())
    vm.update(ports)
    vm["macAddress"] = mac_for_index(index)
    vm["vmName"] = name or f"我的安卓-{index}"
    vm["vmCpuCount"] = int(cfg.get("default_cpu", 4) or 4)
    vm["vmMemoryOfMB"] = int(cfg.get("default_memory_mb", 5120) or 5120)
    if preset == "tablet":
        vm["vmDeviceType"] = 1
        vm["framebufferWidth"] = 2560
        vm["framebufferHeight"] = 1600
        vm["framebufferDPI"] = 320
    try:
        _init_bundle_dirs(bundle)
        _extract_pristine_data(cfg, bundle / "data.qcow2")
        _copy_template_key(template_bundle(), bundle)
        _write_meta(bundle, cfg)
        config.write_json(bundle / "setting/vm.json", vm)
        ensure_links()
    except Exception:
        shutil.rmtree(bundle, ignore_errors=True)
        raise
    return instance_info(index)


def clone_instance(cfg: dict, source_index: int, name: str | None = None) -> dict:
    source = bundle_for_index(source_index)
    if not source:
        raise RuntimeError(f"实例 {source_index} 不存在")
    index = max(discover().keys(), default=-1) + 1
    bundle = _new_bundle_path(index)
    try:
        proc = subprocess.run(
            ["cp", "-cR", str(source), str(bundle)], capture_output=True, text=True
        )
        if proc.returncode != 0 or not bundle.exists():
            shutil.rmtree(bundle, ignore_errors=True)
            shutil.copytree(
                source,
                bundle,
                ignore=shutil.ignore_patterns(
                    "swap.qcow2", "gles_blob_cache_v3.db", "*.log", "kernel.log"
                ),
            )
        shutil.rmtree(bundle / "logs", ignore_errors=True)
        (bundle / "logs").mkdir(parents=True, exist_ok=True)
        for name_to_remove in ("swap.qcow2", "gles_blob_cache_v3.db"):
            try:
                (bundle / name_to_remove).unlink()
            except OSError:
                pass
        boot_shot = bundle / "private_shared/boot_screenshot.png"
        try:
            boot_shot.unlink()
        except OSError:
            pass
        vm = load_vm(index) or deepcopy(_template_vm())
        vm.update(ports_for_index(index, used_ports()))
        vm["macAddress"] = mac_for_index(index)
        vm["vmName"] = name or f"{vm.get('vmName', '我的安卓')} 副本"
        config.write_json(bundle / "setting/vm.json", vm)
        _write_meta(bundle, cfg)
        ensure_links()
    except Exception:
        shutil.rmtree(bundle, ignore_errors=True)
        raise
    return instance_info(index)


def delete_instance(index: int, purge: bool = False) -> None:
    bundle = bundle_for_index(index)
    if not bundle:
        raise RuntimeError(f"实例 {index} 不存在")
    link = config.MUMU_VMS / str(index)
    if link.is_symlink() or link.exists():
        try:
            link.unlink()
        except OSError:
            pass
    if purge:
        shutil.rmtree(bundle, ignore_errors=True)
    else:
        trash = Path.home() / ".Trash"
        trash.mkdir(parents=True, exist_ok=True)
        target = trash / bundle.name
        if target.exists():
            target = trash / f"{bundle.name}.{int(time.time())}"
        shutil.move(str(bundle), str(target))
    ensure_links()


def set_config(index: int, patch: dict) -> dict:
    vm = load_vm(index)
    if vm is None:
        raise RuntimeError(f"实例 {index} 不存在")
    vm.update(patch)
    save_vm(index, vm)
    return vm


def get_config(index: int, key: str | None = None):
    vm = load_vm(index)
    if vm is None:
        raise RuntimeError(f"实例 {index} 不存在")
    if key:
        return vm.get(key)
    return vm


def instance_info(index: int, running=None) -> dict:
    vm = load_vm(index)
    if vm is None:
        raise RuntimeError(f"实例 {index} 不存在")
    bundle = bundle_for_index(index)
    pid = None
    state = "stopped"
    booted = False
    if running is not None:
        pid = running.pid
        state = running.state
        booted = running.booted
    else:
        pid = engine.find_pid(index)
        if pid:
            state = "running"
    return {
        "index": index,
        "name": vm.get("vmName", f"我的安卓-{index}"),
        "bundle_path": str(bundle) if bundle else "",
        "adb_port": vm.get("adbPort"),
        "android_port": vm.get("androidPort"),
        "frontend_port": vm.get("frontendPort"),
        "pid": pid,
        "state": state,
        "booted": booted,
        "state_detail": {"enableScreen": True},
        "vm": vm,
    }
