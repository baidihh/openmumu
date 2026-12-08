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
    recovered = False
    while True:
        ok, detail = check_health(index, timeout)
        stamp = time.strftime("%H:%M:%S")
        if ok:
            print(f"[{stamp}] 实例 {index} 正常", flush=True)
            strikes = 0
        else:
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
