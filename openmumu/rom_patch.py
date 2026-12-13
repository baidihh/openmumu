"""MuMu 1.9.8 Guest 稳定性补丁。

根因：vold / nemuinit / mediaserver 内嵌的 libcrack_check/AndroidRuntime 校验链
会在运行约数百秒后停止 surfaceflinger/adbd、写 /proc/sysrq-trigger；init 的
自定义属性分支还会析构仍 joinable 的 std::thread，导致 PID 1 SIGABRT。

nemuinit 与 mediaserver 的惩罚动作由 libcrack_check::apptools::punish_process
派生线程执行，把该函数入口改为直接返回可以关闭这些线程；vold 反复崩溃还会
触发 init 的 reboot_on_failure 整机重启。system_server / nemuinit / mediaserver
的试用期定时器会持续发送 ctl.stop 与 SIGSTOP，因此补丁分三层：

1. init 侧忽略 ctl.stop，不再停止 surfaceflinger/adbd；
2. bionic kill/tgkill 把 SIGSTOP（19）降级为 0 号信号，全局免疫惩罚冻结；
3. 注释 vold 的 reboot_on_failure，避免崩溃兜底导致整机重启。

watchdog 仍可作为异常场景的自动恢复兜底。这里只修改已核实的指令/字符串点，
不同 ROM 必须按完整窗口唯一匹配，禁止套用固定偏移。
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
PATCH_VERSION = 15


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
    {
        "name": "nemuinit-disable-sigstop-from-file",
        # nemuinit 从文件读出 PID 后调用 kill(pid, SIGSTOP)（0x18AD70）。
        # 惩罚链会用它冻结 adbd/surfaceflinger；把该调用改为 NOP。
        "elf": "/system/bin/nemuinit",
        "offset": 0x18AD40,
        "old": bytes.fromhex(
            "1f0109ebc0000054000100b9480540f908110091480500f9"
            "04000014e1630291e0030aaaeb0b0094e09b40b961028052"
            "345a0a94a1ffff17e00314aa355a0a94"
        ),
        "new": bytes.fromhex(
            "1f0109ebc0000054000100b9480540f908110091480500f9"
            "04000014e1630291e0030aaaeb0b0094e09b40b961028052"
            "1f2003d5a1ffff17e00314aa355a0a94"
        ),
    },
    {
        "name": "runtime-disable-freeze-sigstop",
        # libandroid_runtime 内静态链接了与 nemuinit 相同的 Rust 惩罚库；
        # freeze() 从文件读取 PID 后 kill(pid, SIGSTOP)（0x4D5F64）。
        "elf": "/system/lib64/libandroid_runtime.so",
        "offset": 0x4D5F4C,
        "old": bytes.fromhex(
            "04000014e1a30291e0030aaaf25b1194e0ab40b961028052"
            "a3591194a1ffff17"
        ),
        "new": bytes.fromhex(
            "04000014e1a30291e0030aaaf25b1194e0ab40b961028052"
            "1f2003d5a1ffff17"
        ),
    },
    {
        "name": "runtime-disable-sigstop-wrapper",
        # 低层 SIGSTOP 包装函数（0x5113A4）：调用 kill(pid, 19)。
        "elf": "/system/lib64/libandroid_runtime.so",
        "offset": 0x5113A4,
        "old": bytes.fromhex(
            "fd7bbfa9fd03009161028052906c1094fd7bc1a8c0035fd6"
            "fd7bbfa9fd030091"
        ),
        "new": bytes.fromhex(
            "c0035fd6fd03009161028052906c1094fd7bc1a8c0035fd6"
            "fd7bbfa9fd030091"
        ),
    },
    {
        "name": "bionic-kill-ignore-sigstop",
        # bionic kill(pid, 19) 改为 kill(pid, 0)：全局忽略 SIGSTOP，但保留
        # 其他信号与错误处理。APEX payload 在镜像中有 2 份副本。
        "elf": "/apex/com.android.runtime/lib64/bionic/libc.so",
        "offset": 0xA0350,
        "expected_total": 2,
        "old": bytes.fromhex(
            "281080d2010000d41f0440b1009480dac8eaff54c0035fd6"
            "1f2003d51f2003d5"
        ),
        "new": bytes.fromhex(
            "3f4c0071e103811a281080d2010000d41f0440b1a8eaff54"
            "c0035fd61f2003d5"
        ),
    },
    {
        "name": "bionic-tgkill-ignore-sigstop",
        # tgkill(tgid, tid, 19) 同样降级为 0 号信号。
        "elf": "/apex/com.android.runtime/lib64/bionic/libc.so",
        "offset": 0xA0370,
        "expected_total": 2,
        "old": bytes.fromhex(
            "681080d2010000d41f0440b1009480dac8e9ff54c0035fd6"
            "1f2003d51f2003d5"
        ),
        "new": bytes.fromhex(
            "5f4c0071e203821a681080d2010000d41f0440b1a8e9ff54"
            "c0035fd61f2003d5"
        ),
    },
    {
        "name": "android-runtime-disable-null-write-suicide",
        # AndroidRuntime::MessageHandlerImpl::handleMessage 的惩罚分支会执行
        # mov w8,#0x10; mov w9,#1; strb w9,[x8]，故意写绝对地址 0x10 触发
        # SIGSEGV。nemuinit/mediaserver/system_server/vold 等共有 5 份。
        "elf": "AndroidRuntime",
        "offset": 0x0,
        "expected_total": 5,
        "old": bytes.fromhex("080280522900805209010039"),
        "new": bytes.fromhex("08028052290080521f2003d5"),
    },
    {
        "name": "nemuinit-disable-brk-suicide",
        # 同一 handleMessage 的另一惩罚分支：brk #1 触发 SIGTRAP。
        # 改为跳到函数尾部的正常返回路径（0x18b798）。
        "elf": "/system/bin/nemuinit",
        "offset": 0x18B7B8,
        "old": bytes.fromhex(
            "fd7bc4a8c0035fd6e0430391df540a94200020d4"
            "201600f0002024915f570a94"
        ),
        "new": bytes.fromhex(
            "fd7bc4a8c0035fd6e0430391df540a94f4ffff17"
            "201600f0002024915f570a94"
        ),
    },
    {
        "name": "mediaserver-disable-brk-suicide",
        "elf": "/system/bin/mediaserver",
        "offset": 0x3EDF7C,
        "old": bytes.fromhex(
            "fd7bc4a8c0035fd6e04303919e790094200020d4"
            "600200d000a00b918e790094"
        ),
        "new": bytes.fromhex(
            "fd7bc4a8c0035fd6e04303919e790094f4ffff17"
            "600200d000a00b918e790094"
        ),
    },
    {
        "name": "system-server-disable-brk-suicide",
        "elf": "/system/lib64/libandroid_servers.so",
        "offset": 0x3C1260,
        "old": bytes.fromhex(
            "fd7bc4a8c0035fd6e043039161e91094200020d4"
            "c02400d000003b9191ec1094"
        ),
        "new": bytes.fromhex(
            "fd7bc4a8c0035fd6e043039161e91094f4ffff17"
            "c02400d000003b9191ec1094"
        ),
    },
    {
        "name": "init-disable-vold-reboot-on-failure",
        # AOSP init 对 vold 崩溃的兜底：reboot_on_failure reboot,vold-failed。
        # 惩罚链会让 vold 反复崩溃，最终触发整机重启；把整行改成注释。
        "elf": "/system/etc/init/hw/init.rc",
        "offset": 0x0,  # 位置由窗口唯一匹配决定
        "old": bytes.fromhex(
            "7265626f6f745f6f6e5f6661696c757265207265626f6f742c"
            "766f6c642d6661696c6564"
        ),
        "new": bytes.fromhex(
            "23" + "20" * 35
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
