from __future__ import annotations

import sys
import time

from . import config, instances
from .adb import Adb, AdbError
from .client import Client, MuMuError

HEALTH_MARK = "__OPENMUMU_OK__"


def check_health(index: int, timeout: float = 8) -> tuple[bool, str]:
    """通过 adb shell 判断实例是否还能响应。"""
    if instances.bundle_for_index(index) is None:
        return False, f"实例 {index} 不存在"
    vm = instances.load_vm(index) or {}
    try:
        port = int(vm.get("adbPort"))
    except (TypeError, ValueError):
        return False, f"实例 {index} 没有有效的 adbPort"
    adb = Adb(config.load_config()["adb"])
    try:
        adb.connect(port, timeout=10)
        output = adb.shell(port, f"echo {HEALTH_MARK}", timeout=timeout)
        if HEALTH_MARK in output:
            return True, "ok"
        return False, output.strip()[:200] or "空响应"
    except (AdbError, OSError) as exc:
        return False, str(exc)


def _adb_for(index: int) -> tuple[Adb, int]:
    vm = instances.load_vm(index) or {}
    try:
        port = int(vm.get("adbPort"))
    except (TypeError, ValueError):
        raise AdbError(f"实例 {index} 没有有效的 adbPort") from None
    adb = Adb(config.load_config()["adb"])
    adb.connect(port, timeout=10)
    return adb, port


def check_framework(index: int, timeout: float = 8) -> tuple[bool, str]:
    """检查 framework 是否有焦点窗口。

    ADB 正常并不代表桌面可操作；health HAL 的 Binder 阻塞会让 system_server
    反复重启，此时 mCurrentFocus 长时间为 null。
    """
    try:
        adb, port = _adb_for(index)
        output = adb.shell(
            port,
            "dumpsys window 2>/dev/null | grep mCurrentFocus | head -1",
            timeout=timeout,
        )
    except (AdbError, OSError) as exc:
        return False, str(exc)
    if "mCurrentFocus=null" in output or not output.strip():
        return False, "framework 无焦点窗口"
    if "mCurrentFocus=" in output:
        return True, "ok"
    return False, output.strip()[:200] or "无法读取窗口焦点"


def recover_health(index: int, timeout: float = 90) -> bool:
    """重启 health HIDL 服务，解除 BatteryService 的同步 Binder 等待。"""
    try:
        adb, port = _adb_for(index)
        adb.shell(port, "setprop ctl.restart health-hal-2-0", timeout=8)
        deadline = time.time() + timeout
        while time.time() < deadline:
            time.sleep(5)
            ok, _ = check_framework(index, timeout=8)
            if ok:
                return True
    except (AdbError, OSError):
        pass
    return False


def recover(index: int, boot_timeout: float = 180, attempts: int = 2) -> bool:
    """关闭并重新启动实例，等待 Android 启动完成。"""
    client = Client()
    try:
        client.close(index)
    except MuMuError as exc:
        print(f"  close 失败：{exc}", file=sys.stderr)
    for attempt in range(1, attempts + 1):
        time.sleep(2)
        try:
            client.open(index)
            client.wait_boot(index, timeout=boot_timeout)
        except MuMuError as exc:
            print(f"  第 {attempt} 次启动失败：{exc}", file=sys.stderr)
            try:
                client.close(index)
            except MuMuError:
                pass
            continue
        try:
            client.show()
        except MuMuError:
            pass
        return True
    return False


def run(
    index: int,
    interval: float = 20,
    timeout: float = 8,
    failures: int = 2,
    once: bool = False,
) -> int:
    strikes = 0
    framework_strikes = 0
    recovered = False
    while True:
        ok, detail = check_health(index, timeout)
        stamp = time.strftime("%H:%M:%S")
        if ok:
            strikes = 0
            framework_ok, framework_detail = check_framework(index, timeout)
            if framework_ok:
                framework_strikes = 0
                print(f"[{stamp}] 实例 {index} 正常", flush=True)
            else:
                framework_strikes += 1
                print(
                    f"[{stamp}] 实例 {index} framework 异常"
                    f"（{framework_strikes}/{failures}）：{framework_detail}",
                    flush=True,
                )
                if framework_strikes >= failures:
                    print(f"[{stamp}] 尝试重启 health HAL ...", flush=True)
                    if recover_health(index):
                        print(f"[{stamp}] health HAL 恢复成功", flush=True)
                        framework_strikes = 0
                    else:
                        print(
                            f"[{stamp}] health HAL 恢复失败，升级为整机重启",
                            file=sys.stderr,
                            flush=True,
                        )
                        recovered = recover(index)
                        framework_strikes = 0
        else:
            framework_strikes = 0
            strikes += 1
            print(
                f"[{stamp}] 实例 {index} 异常（{strikes}/{failures}）：{detail}",
                flush=True,
            )
            if strikes >= failures:
                print(f"[{stamp}] 正在重启实例 {index} ...", flush=True)
                started = time.time()
                recovered = recover(index)
                if recovered:
                    print(
                        f"[{stamp}] 实例 {index} 已恢复"
                        f"（{time.time() - started:.0f}s）",
                        flush=True,
                    )
                else:
                    print(f"[{stamp}] 实例 {index} 恢复失败", file=sys.stderr)
                strikes = 0
        if once:
            return 0 if (ok or recovered) else 1
        time.sleep(interval)
