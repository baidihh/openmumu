"""MuMu 1.9.8 Guest 稳定性补丁。

根因：vold / nemuinit / mediaserver 内嵌的 libcrack_check/AndroidRuntime 校验链
会在运行约数百秒后停止 surfaceflinger/adbd、写 /proc/sysrq-trigger；init 的
自定义属性分支还会析构仍 joinable 的 std::thread，导致 PID 1 SIGABRT。

nemuinit 与 mediaserver 的惩罚动作由 libcrack_check::apptools::punish_process
派生线程执行，把该函数入口改为直接返回可以关闭这些线程；但 MuMu 的试用期
定时器仍会经 system_server / nemuinit 发送 ctl.stop 与 SIGSTOP，无法只靠
Guest 二进制补丁完全消除，需要配合 watchdog 自动恢复。

这里只修改已核实的 AArch64 指令点，不修改 nemuinit 的会员判断，也不绕过 vold
的磁盘/网络功能。不同 ROM 必须按完整指令窗口唯一匹配，禁止套用固定偏移。
"""

from __future__ import annotations

import mmap
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from . import config

STATE_PATH = config.HOME / "rom-patches.json"
PATCH_VERSION = 7


class RomPatchError(RuntimeError):
    pass


# 窗口包含目标指令前 16 字节和后 44 字节。file offset 仅用于核对 1.9.8；
# 实际写入位置由完整窗口在磁盘中的唯一匹配决定。
PATCHES = [
    {
        "name": "init-property-thread-lifetime",
        "elf": "/system/bin/init",
        "offset": 0x10CD0C,
        "old": bytes.fromhex(
            "e90f039480000037680600b009214139a9160036"
            "930480529effff17a0020036c8024039c90a40f9"
            "ff7f02a9ff1b00f91f0100720803899a17150091"
            "e00317aa"
        ),
        "new": bytes.fromhex(
            "e90f039480000037680600b00921413918000014"
            "930480529effff17a0020036c8024039c90a40f9"
            "ff7f02a9ff1b00f91f0100720803899a17150091"
            "e00317aa"
        ),
    },
    {
        "name": "init-ignore-ctl-stop",
        "elf": "/system/bin/init",
        "offset": 0xF6100,
        "old": bytes.fromhex(
            "f65741a9fd7bc3a8c0035fd6377eff17"
            "fd7bbea9f30b00f9fd030091f30308aa"
            "2987ff9700e4006f7f1200f9600200ad"
            "f30b40f9fd7bc2a8c0035fd6"
        ),
        "new": bytes.fromhex(
            "f65741a9fd7bc3a8c0035fd6377eff17"
            "fd7bbea9f30b00f9fd030091f30308aa"
            "1f2003d500e4006f7f1200f9600200ad"
            "f30b40f9fd7bc2a8c0035fd6"
        ),
    },
    {
        "name": "vold-ignore-pending-check-messages",
        "elf": "/system/bin/vold",
        "offset": 0x1A2864,
        "old": bytes.fromhex(
            "e00314aaf44f41a9fd7bc2a818420d14fd7bbca9"
            "fc5f01a9f65702a9f44f03a9fd030091ff830bd1"
            "57d03bd5e81640f9a8831ff8280040b91f290071"
            "684d0054"
        ),
        "new": bytes.fromhex(
            "e00314aaf44f41a9fd7bc2a818420d14c0035fd6"
            "fc5f01a9f65702a9f44f03a9fd030091ff830bd1"
            "57d03bd5e81640f9a8831ff8280040b91f290071"
            "684d0054"
        ),
    },
    {
        "name": "vold-disable-punish-process",
        "elf": "/system/bin/vold",
        "offset": 0x284D08,
        "old": bytes.fromhex(
            "22008052fa160194e00313aa17bb0994ff0302d1"
            "fd7b05a9f53300f9f44f07a9fd430191f30300aa"
            "93720194098840f9f40300aa15400091e80300aa"
            "e01300f9"
        ),
        "new": bytes.fromhex(
            "22008052fa160194e00313aa17bb0994c0035fd6"
            "fd7b05a9f53300f9f44f07a9fd430191f30300aa"
            "93720194098840f9f40300aa15400091e80300aa"
            "e01300f9"
        ),
    },
    {
        "name": "nemuinit-disable-punish-process",
        "elf": "/system/bin/nemuinit",
        "offset": 0x1B1BD8,
        "old": bytes.fromhex(
            "ff0302d1fd7b05a9f53300f9f44f07a9fd430191f30300aa"
            "32750194098840f9f40300aa15400091e80300aa"
            "e01300f93f0101f1c300005480620491e10315aa"
        ),
        "new": bytes.fromhex(
            "c0035fd6fd7b05a9f53300f9f44f07a9fd430191f30300aa"
            "32750194098840f9f40300aa15400091e80300aa"
            "e01300f93f0101f1c300005480620491e10315aa"
        ),
    },
    {
        "name": "mediaserver-disable-punish-process",
        "elf": "/system/bin/mediaserver",
        "offset": 0x17B030,
        # vold 与 mediaserver 静态链接了同一份 libcrack，窗口在全盘共 2 份；
        # 两份都应改为直接返回（其中 vold 通常已被上面的补丁命中）。
        "expected_total": 2,
        "old": bytes.fromhex(
            "ff0302d1fd7b05a9f53300f9f44f07a9fd430191f30300aa"
            "93720194098840f9f40300aa15400091e80300aa"
            "e01300f93f0101f1c300005480620491e10315aa"
        ),
        "new": bytes.fromhex(
            "c0035fd6fd7b05a9f53300f9f44f07a9fd430191f30300aa"
            "93720194098840f9f40300aa15400091e80300aa"
            "e01300f93f0101f1c300005480620491e10315aa"
        ),
    },
]


def _find_all(mm: mmap.mmap, needle: bytes) -> list[int]:
    positions: list[int] = []
    start = 0
    while True:
        pos = mm.find(needle, start)
        if pos < 0:
            return positions
        positions.append(pos)
        start = pos + 1


def _find_matches(mm: mmap.mmap, needle: bytes) -> list[int]:
    positions: list[int] = []
    start = 0
    while True:
        pos = mm.find(needle, start)
        if pos < 0:
            return positions
        positions.append(pos)
        if len(positions) > 1:
            return positions
        start = pos + 1


def _merge_writes(
    writes: list[tuple[int, bytes, bytes, str]],
) -> list[tuple[int, bytes, bytes, str]]:
    """合并互相重叠的写入窗口。

    vold 与 mediaserver 共用同一份 libcrack 时，vold 的补丁窗口会把
    mediaserver 窗口的前半段包含在内；两者对重叠区域的改写一致，合并为
    一个更大的写入即可，否则后一次写入前的字节校验会因前一次写入而失败。
    """
    merged: list[tuple[int, bytes, bytes, str]] = []
    for position, old_data, new_data, name in sorted(writes, key=lambda item: item[0]):
        length = len(new_data)
        while True:
            target = None
            for i, (pos, old, new, _) in enumerate(merged):
                if position < pos + len(new) and pos < position + length:
                    target = i
                    break
            if target is None:
                merged.append((position, old_data, new_data, name))
                break
            pos, old, new, prev_name = merged.pop(target)
            lo = min(pos, position)
            hi = max(pos + len(new), position + length)
            old_buf = bytearray(hi - lo)
            old_buf[pos - lo : pos - lo + len(old)] = old
            new_buf = bytearray(hi - lo)
            filled = bytearray(hi - lo)
            new_buf[pos - lo : pos - lo + len(new)] = new
            filled[pos - lo : pos - lo + len(new)] = b"\x01" * len(new)
            for offset in range(position, position + length):
                index = offset - lo
                old_byte = old_data[offset - position]
                new_byte = new_data[offset - position]
                if filled[index]:
                    if new_buf[index] != new_byte:
                        raise RomPatchError(
                            f"{name} 与其他补丁窗口重叠且改写内容冲突"
                        )
                else:
                    old_buf[index] = old_byte
                    new_buf[index] = new_byte
                    filled[index] = 1
            position, old_data, new_data, name = lo, bytes(old_buf), bytes(new_buf), prev_name
    return merged


def _disable_sysrq_strings(mm: mmap.mmap) -> list[int]:
    """把所有可执行文件中的 /proc/sysrq-trigger 路径替换为 /dev/null。

    原字符串长 19 字节，新字符串长 9 字节；剩余字节写 NUL，保持长度不变。
    这样可覆盖 vold、nemuinit、mediaserver 等多个惩罚执行主体，而不必逐一
    patch。只处理 ext4 已分配数据中出现的精确 NUL 结尾字符串。
    """
    old = b"/proc/sysrq-trigger\0"
    replacement = b"/dev/null\0" + b"\0" * (len(old) - len(b"/dev/null\0"))
    positions: list[int] = []
    start = 0
    while True:
        pos = mm.find(old, start)
        if pos < 0:
            break
        positions.append(pos)
        start = pos + 1
    return positions


ODSIGN_OLD = b"group system\n    disabled # does not start with the core class\n\n# Note that odsign"
ODSIGN_NEW = b"group system\n    disabled\n    oneshot" + b" " * 25 + b"\n\n# Note that odsign"
assert len(ODSIGN_OLD) == len(ODSIGN_NEW)


def patch_raw_image(raw_path: Path) -> dict:
    """在 raw 磁盘镜像中定位并应用补丁；可重复执行。"""
    statuses: list[dict] = []
    writes: list[tuple[int, bytes, bytes, str]] = []
    with raw_path.open("r+b") as fh:
        with mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ) as mm:
            for spec in PATCHES:
                old_positions = _find_all(mm, spec["old"])
                new_positions = _find_all(mm, spec["new"])
                expected = int(spec.get("expected_total", 1))
                if len(old_positions) + len(new_positions) != expected:
                    raise RomPatchError(
                        f"无法唯一识别 {spec['name']}："
                        f"original={len(old_positions)}, patched={len(new_positions)}, "
                        f"expected_total={expected}。"
                        "该 ROM 可能不是受支持的 1.9.8，已停止修改。"
                    )
                if old_positions:
                    for position in old_positions:
                        writes.append(
                            (position, spec["old"], spec["new"], spec["name"])
                        )
                    state = "patched"
                else:
                    state = "already_patched"
                statuses.append({"name": spec["name"], "state": state})
            sysrq_positions = _disable_sysrq_strings(mm)
            odsign_old = _find_matches(mm, ODSIGN_OLD)
            odsign_new = _find_matches(mm, ODSIGN_NEW)
            if len(odsign_old) == 1 and not odsign_new:
                writes.append(
                    (odsign_old[0], ODSIGN_OLD, ODSIGN_NEW, "odsign-oneshot")
                )
                statuses.append({"name": "odsign-oneshot", "state": "patched"})
            elif not odsign_old and len(odsign_new) == 1:
                statuses.append({"name": "odsign-oneshot", "state": "already_patched"})
            else:
                raise RomPatchError(
                    "无法唯一识别 odsign.rc 的 disabled 注释行；停止修改。"
                )
            mm.close()
        writes = _merge_writes(writes)
        for position, old_data, new_data, name in writes:
            fh.seek(position)
            if fh.read(len(old_data)) != old_data:
                raise RomPatchError(f"{name} 在写入前发生变化，已停止")
            fh.seek(position)
            fh.write(new_data)
            fh.flush()
        for position in sysrq_positions:
            fh.seek(position)
            if fh.read(20) != b"/proc/sysrq-trigger\0":
                raise RomPatchError(f"sysrq 字符串 {position} 在写入前发生变化")
            fh.seek(position)
            fh.write(b"/dev/null\0" + b"\0" * 10)
        if sysrq_positions:
            fh.flush()
    if sysrq_positions:
        statuses.append({
            "name": "sysrq-trigger-to-dev-null",
            "state": "patched",
            "count": len(sysrq_positions),
        })
    return {"changed": bool(writes or sysrq_positions), "patches": statuses}


def _system_image(cfg: dict) -> tuple[Path, Path]:
    app = Path(cfg["engine_app"])
    resources = app / "Contents/Resources/vms.bundle/Contents/Resources"
    image = resources / "system.qcow2"
    qemu_img = app / "Contents/MacOS/qemu/qemu-img"
    if not image.exists():
        raise RomPatchError(f"找不到 Guest system 镜像：{image}")
    if not qemu_img.exists():
        raise RomPatchError(f"找不到 qemu-img：{qemu_img}")
    return image, qemu_img


def _marker_valid(image: Path) -> bool:
    data = config.read_json(STATE_PATH, {}) or {}
    entry = data.get(str(image))
    if not isinstance(entry, dict) or entry.get("version") != PATCH_VERSION:
        return False
    stat = image.stat()
    return (
        entry.get("size") == stat.st_size
        and entry.get("mtime_ns") == stat.st_mtime_ns
        and entry.get("status") == "patched"
    )


def _save_marker(image: Path, result: dict) -> None:
    data = config.read_json(STATE_PATH, {}) or {}
    stat = image.stat()
    data[str(image)] = {
        "version": PATCH_VERSION,
        "status": "patched",
        "size": stat.st_size,
        "mtime_ns": stat.st_mtime_ns,
        "patched_at": time.time(),
        "patches": result.get("patches", []),
    }
    config.write_json(STATE_PATH, data)


def ensure_system_image(cfg: dict, version: str = "1.9.8") -> dict:
    """确保 1.9.8 system.qcow2 含 Guest 稳定性补丁。

    其他版本没有核对过指令窗口，返回 skipped，绝不尝试套用。
    """
    if version != "1.9.8":
        return {"status": "skipped", "version": version}
    image, qemu_img = _system_image(cfg)
    if _marker_valid(image):
        return {"status": "already_ready", "image": str(image)}

    running = subprocess.run(
        ["pgrep", "-x", "MuMuEmulator"], capture_output=True, text=True, timeout=5
    )
    if running.returncode == 0 and running.stdout.strip():
        raise RomPatchError("修改共享 system 镜像前请先关闭所有 MuMu 模拟器实例")

    free = shutil.disk_usage(config.HOME).free
    if free < 6 * 1024**3:
        raise RomPatchError("ROM 补丁临时转换至少需要 6 GiB 可用磁盘空间")

    resources = image.parent
    backup = resources / "system.qcow2.orig"
    fd, temp_name = tempfile.mkstemp(prefix=".rom-patch-", dir=resources)
    os.close(fd)
    staged_qcow = Path(temp_name)
    workdir = Path(tempfile.mkdtemp(prefix=".rom-patch-work-", dir=resources))
    raw = workdir / "system.raw"
    try:
        staged_qcow.unlink()
        convert = subprocess.run(
            [str(qemu_img), "convert", "-f", "qcow2", "-O", "raw", "-S", "4096",
             str(image), str(raw)],
            capture_output=True, timeout=1800,
        )
        if convert.returncode != 0:
            raise RomPatchError(
                "转换 system.qcow2 失败："
                + convert.stderr.decode("utf-8", "replace")[-800:]
            )
        result = patch_raw_image(raw)
        rebuilt = workdir / "system-patched.qcow2"
        convert_back = subprocess.run(
            [str(qemu_img), "convert", "-f", "raw", "-O", "qcow2",
             "-o", "compat=1.1,lazy_refcounts=on", str(raw), str(rebuilt)],
            capture_output=True, timeout=1800,
        )
        if convert_back.returncode != 0:
            raise RomPatchError(
                "重建 system.qcow2 失败："
                + convert_back.stderr.decode("utf-8", "replace")[-800:]
            )
        check = subprocess.run(
            [str(qemu_img), "check", str(rebuilt)],
            capture_output=True, timeout=600,
        )
        if check.returncode != 0:
            raise RomPatchError("重建后的 system.qcow2 未通过 qemu-img check")
        if result["changed"] and not backup.exists():
            shutil.copy2(image, backup)
        shutil.copymode(image, rebuilt)
        os.replace(rebuilt, image)
        _save_marker(image, result)
        return {
            "status": "patched" if result["changed"] else "already_patched",
            "image": str(image),
            "backup": str(backup) if backup.exists() else None,
            "patches": result["patches"],
        }
    except RomPatchError:
        raise
    except (OSError, subprocess.SubprocessError) as exc:
        raise RomPatchError(f"ROM 补丁失败：{exc}") from exc
    finally:
        if staged_qcow.exists():
            staged_qcow.unlink()
        shutil.rmtree(workdir, ignore_errors=True)
