#!/usr/bin/env python3
"""OpenMuMu 自动化示例：启动实例、检查型号、截图、打开设置并 dump UI。"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from openmumu.client import MuMuClient


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("index", type=int, nargs="?", default=1)
    parser.add_argument("--no-close", action="store_true")
    args = parser.parse_args()

    client = MuMuClient()
    info = client.open(args.index)
    print(f"启动实例 {args.index}: state={info['state']} pid={info.get('pid')}")
    info = client.wait_boot(args.index, timeout=180)
    print(f"启动完成: booted={info.get('booted')} adb={info.get('adb_port')}")

    model = client.shell(args.index, "getprop ro.product.model")["output"].strip()
    print(f"机型: {model}")

    shot = client.screenshot(args.index, str(Path.cwd() / f"vm-{args.index}.png"))
    print(f"截图: {shot['path']} ({shot['width']}x{shot['height']})")

    client.app_open(args.index, "com.android.settings")
    client.wait_boot(args.index, timeout=10)
    ui = client.ui_dump(args.index)
    print(f"UI XML: {ui['length']} bytes")

    if not args.no_close:
        client.close(args.index)
        print("已关闭实例")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
