#!/usr/bin/env python3
"""MuMuPlayer 本地控制客户端（不依赖官方 mumu-cli）。

协议：HTTP POST 到 127.0.0.1:<remotePort>
  /device          {"action": "...", "params": {...}}
  /device/setting  {"action": "update", "params": {"index": N, "setting": {...}}}
  /device/app      {"action": "install|uninstall|open|close|status", "params": {"index": N, ...}}
  /device/cmd      {"action": "run|tools", "params": {"index": N, ...}}

端口来自 ~/Library/Application Support/com.netease.mumu.nemux/setting/common.json 的 remotePort。
无鉴权头，但要求 MuMuPlayer 已启动并已登录账号。
"""

import argparse
import json
import os
import sys
import urllib.error
import urllib.request

COMMON = os.path.expanduser(
    "~/Library/Application Support/com.netease.mumu.nemux/setting/common.json"
)


def server_port():
    try:
        with open(COMMON) as f:
            return int(json.load(f)["remotePort"])
    except Exception:
        return 21000


def call(path, payload, timeout=120):
    data = json.dumps(payload).encode()
    ports = [server_port()]
    if 21000 not in ports:
        ports.append(21000)  # App 有时会把 common.json 写回旧端口，这里兜底
    last_error = None
    for port in ports:
        url = f"http://127.0.0.1:{port}{path}"
        req = urllib.request.Request(
            url, data=data, headers={"Content-Type": "application/json"}
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = resp.read().decode("utf-8", "replace")
            return json.loads(body)
        except urllib.error.URLError as e:
            last_error = e
        except json.JSONDecodeError:
            sys.exit(f"非 JSON 响应：{body[:300]}")
    sys.exit(f"请求失败：{last_error}（MuMuPlayer 是否已启动？）")


def device(action, params=None):
    payload = {"action": action}
    if params is not None:
        payload["params"] = params
    return call("/device", payload)


def app(action, index, **fields):
    return call("/device/app", {"action": action, "params": {"index": index, **fields}})


def main():
    p = argparse.ArgumentParser(description="MuMuPlayer 独立控制客户端")
    sub = p.add_subparsers(dest="command", required=True)

    sub.add_parser("list", help="列出所有实例")
    for name, help_text in [
        ("info", "实例详情"),
        ("open", "启动实例"),
        ("close", "关闭实例"),
        ("restart", "重启实例"),
        ("clone", "克隆实例"),
    ]:
        sp = sub.add_parser(name, help=help_text)
        sp.add_argument("index", type=int)

    sub.add_parser("create", help="创建实例").add_argument(
        "--type", default="phone", choices=["phone", "tablet"]
    )
    sub.add_parser("hide", help="隐藏窗口")
    sub.add_parser("show-window", help="显示窗口")

    sp = sub.add_parser("config", help="修改实例配置")
    sp.add_argument("index", type=int)
    sp.add_argument("setting", help='JSON，例如 \'{"vmCpuCount":4}\'')

    sp = sub.add_parser("install", help="安装 APK")
    sp.add_argument("index", type=int)
    sp.add_argument("path")

    sp = sub.add_parser("uninstall", help="卸载应用")
    sp.add_argument("index", type=int)
    sp.add_argument("package")

    for name, action in [("app-open", "open"), ("app-close", "close"), ("app-status", "status")]:
        sp = sub.add_parser(name, help=f"{action} 应用")
        sp.add_argument("index", type=int)
        sp.add_argument("package")

    sp = sub.add_parser("cmd", help="在实例内执行 shell 命令")
    sp.add_argument("index", type=int)
    sp.add_argument("shell_cmd")

    sp = sub.add_parser("tool", help="点击工具栏，例如 goBack / goHome")
    sp.add_argument("index", type=int)
    sp.add_argument("type")

    a = p.parse_args()

    if a.command == "list":
        out = device("show")
    elif a.command in ("info", "open", "close", "restart", "clone"):
        out = device(a.command, {"index": a.index})
    elif a.command == "create":
        out = device("create", {"type": a.type})
    elif a.command == "hide":
        out = device("hide")
    elif a.command == "show-window":
        out = device("show")
    elif a.command == "config":
        out = call(
            "/device/setting",
            {"action": "update", "params": {"index": a.index, "setting": json.loads(a.setting)}},
        )
    elif a.command == "install":
        out = app("install", a.index, path=os.path.abspath(a.path))
    elif a.command == "uninstall":
        out = app("uninstall", a.index, package=a.package)
    elif a.command == "app-open":
        out = app("open", a.index, package=a.package)
    elif a.command == "app-close":
        out = app("close", a.index, package=a.package)
    elif a.command == "app-status":
        out = app("status", a.index, package=a.package)
    elif a.command == "cmd":
        out = call("/device/cmd", {"action": "run", "params": {"index": a.index, "cmd": a.shell_cmd}})
    elif a.command == "tool":
        out = call("/device/cmd", {"action": "tools", "params": {"index": a.index, "cmd": a.type}})
    else:
        sys.exit("未知命令")

    print(json.dumps(out, ensure_ascii=False, indent=2))
    sys.exit(0 if out.get("errcode") == 0 else 1)


if __name__ == "__main__":
    main()
