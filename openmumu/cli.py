from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import sys
import time
from pathlib import Path

from . import (
    __version__,
    adb as adb_module,
    compat,
    config,
    engine,
    instances,
    rom_patch,
    surface,
    watchdog,
)
from .client import Client, MuMuError, daemon_info, start_daemon, stop_daemon


def _print_json(data) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def _print_table(items: list[dict]) -> None:
    if not items:
        print("（无实例）")
        return
    headers = ["IDX", "NAME", "STATE", "BOOT", "ADB", "PID"]
    rows = []
    for item in sorted(items, key=lambda x: x.get("index", 0)):
        name = str(item.get("name", ""))
        if len(name) > 26:
            name = name[:25] + "…"
        rows.append(
            [
                str(item.get("index", "")),
                name,
                str(item.get("state", "")),
                "yes" if item.get("booted") else "no",
                str(item.get("adb_port", "")),
                str(item.get("pid") or ""),
            ]
        )
    widths = [len(h) for h in headers]
    for row in rows:
        for i, value in enumerate(row):
            widths[i] = max(widths[i], len(value))
    line = "  ".join(h.ljust(widths[i]) for i, h in enumerate(headers))
    print(line)
    print("  ".join("-" * width for width in widths))
    for row in rows:
        print("  ".join(value.ljust(widths[i]) for i, value in enumerate(row)))


def _client(args) -> Client:
    return Client(port=args.port, autostart=not args.no_autostart)


def _simple(args, result):
    if args.json:
        _print_json(result)
    else:
        print("OK")
    return 0


def _doctor(args) -> int:
    cfg = config.load_config()
    result = {}
    lines = []

    def check(name, ok, detail=""):
        result[name] = {"ok": bool(ok), "detail": str(detail)}
        lines.append(f"[{'ok' if ok else '!!'}] {name}: {detail}")

    check("engine", Path(cfg["engine"]).exists(), cfg["engine"])
    patch_status = engine.file_auth_patch_status(Path(cfg["engine"]))
    check(
        "engine_auth_patch",
        patch_status == "patched",
        patch_status or "无法读取引擎二进制",
    )
    for version, profile in sorted((cfg.get("engines") or {}).items()):
        profile_path = Path(profile.get("engine", ""))
        profile_patches = engine.ENGINE_VERSIONS.get(version, {}).get(
            "patches", engine.AUTH_PATCHES
        )
        profile_status = engine.file_auth_patch_status(profile_path, profile_patches)
        check(
            f"engine_{version}",
            profile_path.exists() and profile_status == "patched",
            f"{profile_status or 'missing'} {profile_path}",
        )
    check("adb", Path(cfg["adb"]).exists(), cfg["adb"])
    resources = (
        Path(cfg["engine_app"]) / "Contents/Resources/vms.bundle/Contents/Resources"
    )
    check("system_image", (resources / "system.qcow2").exists(), str(resources / "system.qcow2"))
    check("template_image", (resources / "data.qcow2.gz").exists(), str(resources / "data.qcow2.gz"))
    check("clang", bool(shutil.which("clang")), shutil.which("clang") or "-")
    try:
        host = surface.ensure_host(cfg)
        check("iosurface_host", host.exists(), str(host))
    except Exception as exc:
        check("iosurface_host", False, exc)
    try:
        uuid = config.platform_uuid()
        key = config.token_key(cfg)
        result["platform_uuid"] = uuid
        result["token_key"] = key[:6] + "…" + key[-4:]
        check("platform_uuid", True, uuid)
        check("token_key", len(key) == 32, key[:6] + "…" + key[-4:])
    except Exception as exc:
        check("platform_uuid", False, exc)
    players = engine.mumu_player_pids()
    check(
        "mumu_player_quit",
        not players,
        "未运行" if not players else f"正在运行 pid={players}（OpenMuMu 需要独占实例）",
    )
    info = daemon_info()
    control_ok = (
        bool(info and int(info.get("control_port", 0)) == int(cfg["control_port"]))
        or config.port_is_free(int(cfg["control_port"]), reuse=True)
    )
    engine_ok = (
        bool(info and int(info.get("engine_port", 0)) == int(cfg["engine_api_port"]))
        or config.port_is_free(int(cfg["engine_api_port"]), reuse=True)
    )
    check("control_port", control_ok, cfg["control_port"])
    check("engine_port", engine_ok, cfg["engine_api_port"])
    if not players:
        instances.ensure_links()
    found = instances.discover()
    check("instances", True, f"{len(found)} 个：{sorted(found)}")
    fp = compat.fingerprint(cfg)
    ev = compat.evaluate(fp)
    result["compatibility"] = ev
    check("compat", ev["level"] != "incompatible", compat.summary_line(ev))
    caps_line = " ".join(
        f"{name}={compat.cap_symbol(value)}"
        for name, value in ev["capabilities"].items()
    )
    lines.append(f"[--] capabilities: {caps_line}")
    for reason in ev.get("reasons", []):
        lines.append(f"[!!] {reason}")
    if info:
        result["daemon"] = info
        lines.append(
            f"[ok] daemon: pid={info.get('pid')} control={info.get('control_port')} "
            f"engine={info.get('engine_port')} running={[x['index'] for x in info.get('running', [])]}"
        )
    else:
        lines.append("[--] daemon: 未运行（mumuctl 会在首次命令时自动启动）")
    if args.json:
        _print_json(result)
    else:
        print("\n".join(lines))
    return 0


def _daemon(args) -> int:
    if args.action == "start":
        info = start_daemon()
        print(
            f"daemon 已启动：pid={info.get('pid')} control={info.get('control_port')} "
            f"engine={info.get('engine_port')}"
        )
        return 0
    if args.action == "stop":
        stop_daemon()
        print("daemon 已停止")
        return 0
    if args.action == "restart":
        stop_daemon()
        info = start_daemon()
        print(
            f"daemon 已重启：pid={info.get('pid')} control={info.get('control_port')} "
            f"engine={info.get('engine_port')}"
        )
        return 0
    info = daemon_info()
    if not info:
        print("daemon 未运行")
        return 1
    if args.json:
        _print_json(info)
    else:
        compat_info = info.get("compat") or {}
        print(
            f"daemon 运行中：pid={info.get('pid')} control={info.get('control_port')} "
            f"engine={info.get('engine_port')} compat={compat_info.get('level', '-')} "
            f"运行实例={[x['index'] for x in info.get('running', [])]}"
        )
    return 0


def _run_list(args) -> int:
    client = _client(args)
    items = client.list()
    if args.json:
        _print_json(items)
    else:
        _print_table(items)
    try:
        ev = client.compat()
        if ev.get("level") != "verified":
            print(f"警告：{compat.summary_line(ev)}", file=sys.stderr)
    except MuMuError:
        pass
    return 0


def _print_compat(data: dict, probe: bool = False) -> None:
    if probe:
        results = data.get("results", {})
        print("探针结果：")
        for name, result in results.items():
            ok = result.get("ok") if isinstance(result, dict) else bool(result)
            detail = result.get("detail") if isinstance(result, dict) else ""
            print(f"  {name:14} {'ok' if ok else 'FAIL':7} {detail or ''}")
        data = data.get("compat", {})
    fp = data.get("fingerprint", {})
    print(
        f"MuMuPlayer {fp.get('mumu_version') or '未知'} / engine "
        f"{fp.get('engine_version') or '未知'} — {data.get('level')}"
    )
    print(f"profile: {fp.get('profile_id')}")
    print(f"arch: {fp.get('arch')}  macOS: {fp.get('macos')}")
    print(
        f"token_salt: {fp.get('token_salt')}  "
        f"token_key_ready={fp.get('token_key_ready')}  "
        f"uuid_ready={fp.get('platform_uuid_ready')}"
    )
    print(f"manager_sha256: {fp.get('manager_sha256')}")
    print(f"engine_sha256: {fp.get('engine_sha256')}")
    print("capabilities:")
    for name, value in (data.get("capabilities") or {}).items():
        print(f"  {name:14} {compat.cap_symbol(value)}")
    unknown = data.get("unknown_endpoints") or []
    print("unknown endpoints: " + (", ".join(unknown) if unknown else "none"))
    probe_info = data.get("last_probe") or {}
    if probe_info.get("at"):
        stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(probe_info["at"]))
        print(f"last probe: {stamp} (instance {probe_info.get('index')})")
    for reason in data.get("reasons") or []:
        print(f"reason: {reason}")
    for item in data.get("remediation") or []:
        print(f"next: {item}")


def _run_compat(args) -> int:
    client = _client(args)
    if args.probe is not None:
        data = client.probe(args.probe, timeout=args.timeout, close=args.close)
        probe = True
    else:
        data = client.compat()
        probe = False
    if args.json:
        _print_json(data)
    else:
        _print_compat(data, probe=probe)
    level = data.get("level") if "level" in data else (data.get("compat") or {}).get("level")
    return 2 if level == "incompatible" else 0


def _run_probe(args) -> int:
    client = _client(args)
    data = client.probe(args.index, timeout=args.timeout, close=args.close)
    if args.json:
        _print_json(data)
    else:
        _print_compat(data, probe=True)
    level = (data.get("compat") or {}).get("level")
    return 2 if level == "incompatible" else 0


def _run_setup(args) -> int:
    cfg = config.load_config()
    if sys.platform != "darwin" or platform.machine() != "arm64":
        print("错误：OpenMuMu 目前仅支持 macOS Apple Silicon (arm64)", file=sys.stderr)
        return 1
    if not Path(cfg["engine"]).exists():
        print(
            "错误：找不到 MuMuEmulator 引擎。请先安装 MuMuPlayer 1.9.8："
            "https://a11.gdl.netease.com/MuMuPlayer_1.9.8_default.dmg",
            file=sys.stderr,
        )
        return 1
    config.ensure_dirs()
    try:
        prepared = engine.prepare_open_engine(cfg)
        default_manager_app = cfg.get("manager_app")
        config.save_config(cfg)
        print(f"open engine: {prepared}")
        try:
            rom_result = rom_patch.ensure_system_image(cfg, "1.9.8")
            print(f"guest rom: {rom_result['status']}")
        except rom_patch.RomPatchError as exc:
            print(f"Guest 稳定性补丁未应用：{exc}", file=sys.stderr)
        if Path("/Applications/MuMuPlayer.app/Contents/MacOS/MuMuEmulator.app").exists():
            try:
                prepared1106 = engine.prepare_open_engine(cfg, version="1.10.6")
                profiles = cfg.setdefault("engines", {})
                profiles["1.10.6"] = {
                    key: cfg[key]
                    for key in ("engine", "engine_app", "adb", "manager_app")
                    if cfg.get(key)
                }
                # 主配置仍以 1.9.8 为默认，1.10.6 只作为按实例选择的 profile。
                engine.prepare_open_engine(cfg, version="1.9.8")
                if default_manager_app:
                    cfg["manager_app"] = default_manager_app
                config.save_config(cfg)
                print(f"open engine 1.10.6: {prepared1106}")
            except engine.EnginePatchError as exc:
                print(f"跳过 1.10.6 引擎：{exc}", file=sys.stderr)
    except engine.EnginePatchError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1
    if not shutil.which("clang"):
        print(
            "警告：找不到 clang；IOSurface 宿主需要 Xcode Command Line Tools。",
            file=sys.stderr,
        )
    try:
        host = surface.ensure_host(cfg)
        print(f"iosurface_host: {host}")
    except Exception as exc:
        print(f"错误：编译 iosurface_host 失败：{exc}", file=sys.stderr)
        return 1
    root = Path(__file__).resolve().parents[1]
    if args.no_link:
        print("跳过 ~/.local/bin 启动器安装")
    else:
        bin_dir = Path.home() / ".local/bin"
        bin_dir.mkdir(parents=True, exist_ok=True)
        for name in ("mumuctl", "mumud"):
            target = bin_dir / name
            if target.exists() and not args.force:
                print(f"保留已有 {target}")
                continue
            launcher = root / name
            module = "cli" if name == "mumuctl" else "daemon"
            if launcher.exists():
                body = f'#!/bin/zsh\ncd "{root}"\nexec "{launcher}" "$@"\n'
            else:
                body = (
                    f'#!/bin/zsh\ncd "{root}"\nexec "{sys.executable}" '
                    f'-m openmumu.{module} "$@"\n'
                )
            target.write_text(body)
            target.chmod(0o755)
            print(f"安装 {target}")
    fp = compat.fingerprint(cfg)
    ev = compat.evaluate(fp)
    print(compat.summary_line(ev))
    profiles = cfg.get("engines") or {}
    for version, profile in sorted(profiles.items()):
        profile_cfg = {**cfg, **profile}
        profile_ev = compat.evaluate(compat.fingerprint(profile_cfg))
        print(f"MuMu {version}: {profile_ev['level']}")
    print("下一步：mumuctl doctor && mumuctl demo")
    return 0


def _run_demo(args) -> int:
    client = _client(args)
    info = client.create(name="OpenMuMu Demo", preset="phone")
    index = info["index"]
    print(f"创建 demo 实例 {index}")
    try:
        client.open(index)
        info = client.wait_boot(index, timeout=args.timeout)
        shot = client.screenshot(index, str(config.LOG_DIR / "demo.png"))
        print(
            f"启动成功：{info.get('name')} adb={info.get('adb_port')} "
            f"booted={info.get('booted')}"
        )
        print(f"截图：{shot.get('path')} ({shot.get('width')}x{shot.get('height')})")
        model = client.shell(index, "getprop ro.product.model")["output"].strip()
        print(f"机型：{model}")
    finally:
        if not args.keep:
            try:
                client.close(index)
            except MuMuError:
                pass
            try:
                client.delete(index, purge=True)
            except MuMuError:
                pass
            print("demo 实例已清理")
        else:
            print(f"保留实例 {index}")
    return 0


def _run_open(args) -> int:
    client = _client(args)
    try:
        ev = client.compat()
        if ev.get("level") != "verified":
            print(f"警告：{compat.summary_line(ev)}", file=sys.stderr)
    except MuMuError:
        pass
    info = client.open(args.index, strict=args.strict)
    if args.wait:
        info = client.wait_boot(args.index, timeout=args.timeout)
    if args.json:
        _print_json(info)
    else:
        _print_table([info])
    return 0


def _run_watchdog(args) -> int:
    return watchdog.run(
        args.index,
        interval=args.interval,
        timeout=args.timeout,
        failures=args.failures,
        once=args.once,
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mumuctl",
        description="OpenMuMu 本地模拟器控制台（不依赖 MuMuPlayer 账号/云服务）",
    )
    parser.add_argument("--version", action="version", version=f"mumuctl {__version__}")
    parser.add_argument("--json", action="store_true", help="输出原始 JSON")
    parser.add_argument("--port", type=int, default=None, help="覆盖控制端口")
    parser.add_argument("--no-autostart", action="store_true", help="不自动启动守护进程")
    parser.add_argument("--strict", action="store_true", help="兼容性未验证时拒绝启动实例")
    sub = parser.add_subparsers(dest="command", required=True)

    d = sub.add_parser("daemon", help="守护进程")
    d.add_argument("action", choices=["start", "stop", "status", "restart"])
    d.set_defaults(func=_daemon)

    sub.add_parser("doctor", help="环境自检").set_defaults(func=_doctor)

    sub.add_parser("version", help="版本").set_defaults(
        func=lambda args: (print(__version__), 0)[1]
    )

    def cmd(name, func, help_text):
        p = sub.add_parser(name, help=help_text)
        p.set_defaults(func=func)
        return p

    p = cmd("compat", None, "兼容性检查")
    p.add_argument("--probe", type=int, default=None, help="对指定实例运行启动探针")
    p.add_argument("--timeout", type=float, default=180)
    p.add_argument("--close", action="store_true", help="探针结束关闭本次新开的实例")

    p = cmd("probe", None, "运行兼容性启动探针")
    p.add_argument("index", type=int)
    p.add_argument("--timeout", type=float, default=180)
    p.add_argument("--close", action="store_true")

    p = cmd("setup", None, "环境安装与首次配置")
    p.add_argument("--no-link", action="store_true", help="不安装 ~/.local/bin 启动器")
    p.add_argument("--force", action="store_true", help="覆盖已有启动器")

    p = cmd("demo", None, "一键演示：新建、开机、截图、清理")
    p.add_argument("--keep", action="store_true", help="保留 demo 实例")
    p.add_argument("--timeout", type=float, default=180)
    p = cmd("list", None, "列出实例")
    p = cmd("info", lambda a: (_print_json(_client(a).info(a.index)) or 0), "实例详情")
    p.add_argument("index", type=int)

    p = cmd("open", None, "启动实例")
    p.add_argument("index", type=int)
    p.add_argument("--wait", action="store_true", help="等待 Android 启动完成")
    p.add_argument("--timeout", type=float, default=180)

    p = cmd("close", lambda a: (_print_json(_client(a).close(a.index)) or 0), "关闭实例")
    p.add_argument("index", type=int)

    p = cmd("restart", None, "重启实例")
    p.add_argument("index", type=int)
    p.add_argument("--wait", action="store_true", help="等待 Android 启动完成")
    p.add_argument("--timeout", type=float, default=180)

    p = cmd("create", None, "新建实例")
    p.add_argument("--name", default=None)
    p.add_argument("--preset", choices=["phone", "tablet"], default="phone")

    p = cmd("clone", None, "克隆实例")
    p.add_argument("index", type=int)
    p.add_argument("--name", default=None)

    p = cmd("delete", None, "删除实例（默认移到废纸篓）")
    p.add_argument("index", type=int)
    p.add_argument("--purge", action="store_true", help="彻底删除，不进废纸篓")

    p = cmd("install", None, "安装 APK")
    p.add_argument("index", type=int)
    p.add_argument("apk")
    p = cmd("uninstall", None, "卸载应用")
    p.add_argument("index", type=int)
    p.add_argument("package")

    for name, method in [
        ("app-open", "app_open"),
        ("app-close", "app_close"),
        ("app-status", "app_status"),
    ]:
        p = cmd(name, None, name)
        p.add_argument("index", type=int)
        p.add_argument("package")

    p = cmd("shell", None, "执行 adb shell 命令")
    p.add_argument("index", type=int)
    p.add_argument("shell_command", nargs=argparse.REMAINDER)

    p = cmd("adb", None, "使用实例当前 ADB 端口透传 adb 参数，如：adb 4 logcat")
    p.add_argument("index", type=int)
    p.add_argument("adb_args", nargs=argparse.REMAINDER)

    p = cmd("tap", lambda a: _simple(a, _client(a).tap(a.index, a.x, a.y)), "点击")
    p.add_argument("index", type=int)
    p.add_argument("x", type=int)
    p.add_argument("y", type=int)

    p = cmd("swipe", None, "滑动")
    p.add_argument("index", type=int)
    p.add_argument("x1", type=int)
    p.add_argument("y1", type=int)
    p.add_argument("x2", type=int)
    p.add_argument("y2", type=int)
    p.add_argument("--duration", type=int, default=300)

    p = cmd("text", None, "输入文本")
    p.add_argument("index", type=int)
    p.add_argument("text", nargs=argparse.REMAINDER)

    p = cmd("key", lambda a: _simple(a, _client(a).key(a.index, a.key)), "按键")
    p.add_argument("index", type=int)
    p.add_argument("key")

    p = cmd("screenshot", None, "截图")
    p.add_argument("index", type=int)
    p.add_argument("-o", "--output", default=None)
    p.add_argument("--base64", action="store_true")

    p = cmd("ui", None, "导出 UI XML")
    p.add_argument("index", type=int)
    p.add_argument("-o", "--output", default=None)
    p.add_argument("--print", action="store_true", dest="print_xml")

    p = cmd("logcat", None, "读取 logcat")
    p.add_argument("index", type=int)
    p.add_argument("-n", "--lines", type=int, default=200)

    p = cmd("push", None, "推送文件")
    p.add_argument("index", type=int)
    p.add_argument("local")
    p.add_argument("remote")
    p = cmd("pull", None, "拉取文件")
    p.add_argument("index", type=int)
    p.add_argument("remote")
    p.add_argument("local")

    p = cmd("wait-boot", None, "等待启动完成")
    p.add_argument("index", type=int)
    p.add_argument("--timeout", type=float, default=180)

    p = cmd("config", None, "修改实例配置")
    p.add_argument("index", type=int)
    p.add_argument("setting")
    p = cmd("config-get", None, "读取实例配置")
    p.add_argument("index", type=int)
    p.add_argument("key", nargs="?", default=None)

    cmd("hide", lambda a: (_print_json(_client(a).hide()) or 0), "隐藏模拟器窗口")
    cmd("show", lambda a: (_print_json(_client(a).show()) or 0), "显示模拟器窗口")
    p = cmd("watchdog", None, "监控 ADB shell，卡死时自动重启实例")
    p.add_argument("index", type=int)
    p.add_argument("--interval", type=float, default=20, help="检查间隔秒数")
    p.add_argument("--timeout", type=float, default=8, help="单次 shell 超时秒数")
    p.add_argument("--failures", type=int, default=2, help="连续失败几次后重启")
    p.add_argument("--once", action="store_true", help="只检查一次，不循环")
    cmd("token", lambda a: (print(engine.mint_token(config.load_config())), 0)[1], "打印引擎启动 token")
    return parser


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "open":
            return _run_open(args)
        if args.command == "watchdog":
            return _run_watchdog(args)
        if args.command == "list":
            return _run_list(args)
        if args.command == "compat":
            return _run_compat(args)
        if args.command == "probe":
            return _run_probe(args)
        if args.command == "setup":
            return _run_setup(args)
        if args.command == "demo":
            return _run_demo(args)
        if args.command == "restart":
            client = _client(args)
            info = client.restart(args.index, strict=args.strict)
            if args.wait:
                info = client.wait_boot(args.index, timeout=args.timeout)
            _print_json(info) if args.json else _print_table([info])
            return 0
        if args.command == "create":
            client = _client(args)
            info = client.create(name=args.name, preset=args.preset)
            _print_json(info) if args.json else _print_table([info])
            return 0
        if args.command == "clone":
            client = _client(args)
            info = client.clone(args.index, name=args.name)
            _print_json(info) if args.json else _print_table([info])
            return 0
        if args.command == "delete":
            client = _client(args)
            result = client.delete(args.index, purge=args.purge)
            _print_json(result)
            return 0
        if args.command == "install":
            client = _client(args)
            result = client.install(args.index, args.apk)
            if args.json:
                _print_json(result)
            else:
                print(result.get("output", "").strip())
                print(f"package: {result.get('package')}")
            return 0
        if args.command in ("uninstall", "app-open", "app-close", "app-status"):
            client = _client(args)
            method = {
                "uninstall": client.uninstall,
                "app-open": client.app_open,
                "app-close": client.app_close,
                "app-status": client.app_status,
            }[args.command]
            result = method(args.index, args.package)
            _print_json(result) if args.json else print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
        if args.command == "shell":
            command = " ".join(args.shell_command).strip()
            if not command:
                raise MuMuError("缺少命令")
            result = _client(args).shell(args.index, command)
            if args.json:
                _print_json(result)
            else:
                output = result.get("output", "")
                sys.stdout.write(output)
                if output and not output.endswith("\n"):
                    sys.stdout.write("\n")
            code = result.get("exit_code")
            return int(code) if isinstance(code, int) and code != 0 else 0
        if args.command == "adb":
            adb_args = list(args.adb_args)
            if adb_args and adb_args[0] == "--":
                adb_args = adb_args[1:]
            if not adb_args:
                raise MuMuError("缺少 adb 参数，例如：mumuctl adb 4 shell id")
            client = _client(args)
            info = client.info(args.index)
            port = int(info.get("adb_port") or 0)
            if not port:
                raise MuMuError(f"实例 {args.index} 未配置 ADB 端口")
            adb_client = adb_module.Adb(config.load_config()["adb"])
            try:
                adb_client.connect(port, timeout=10)
            except Exception:
                pass
            return adb_client.passthrough(port, adb_args)
        if args.command == "text":
            text = " ".join(args.text)
            result = _client(args).text(args.index, text)
            _print_json(result) if args.json else None
            return 0
        if args.command == "swipe":
            result = _client(args).swipe(
                args.index, args.x1, args.y1, args.x2, args.y2, args.duration
            )
            _print_json(result) if args.json else None
            return 0
        if args.command == "screenshot":
            result = _client(args).screenshot(args.index, args.output, args.base64)
            if args.json:
                _print_json(result)
            elif args.base64:
                print(result.get("base64", ""))
            else:
                print(result.get("path", ""))
            return 0
        if args.command == "ui":
            result = _client(args).ui_dump(args.index, args.output)
            if args.json:
                _print_json(result)
            elif args.print_xml:
                print(result.get("xml", ""))
            elif result.get("path"):
                print(result["path"])
            else:
                print(f"{result.get('length', 0)} bytes")
            return 0
        if args.command == "logcat":
            result = _client(args).logcat(args.index, args.lines)
            if args.json:
                _print_json(result)
            else:
                sys.stdout.write(result.get("output", ""))
            return 0
        if args.command in ("push", "pull"):
            client = _client(args)
            result = (
                client.push(args.index, args.local, args.remote)
                if args.command == "push"
                else client.pull(args.index, args.remote, args.local)
            )
            _print_json(result) if args.json else print(result.get("output", "").strip())
            return 0
        if args.command == "wait-boot":
            info = _client(args).wait_boot(args.index, timeout=args.timeout)
            _print_json(info) if args.json else _print_table([info])
            return 0
        if args.command == "config":
            setting = json.loads(args.setting)
            result = _client(args).config_set(args.index, setting)
            _print_json(result)
            return 0
        if args.command == "config-get":
            result = _client(args).config_get(args.index, args.key)
            if args.json:
                _print_json(result)
            elif args.key:
                print(json.dumps(result.get("setting"), ensure_ascii=False, indent=2))
            else:
                _print_json(result.get("setting"))
            return 0
        return int(args.func(args) or 0)
    except MuMuError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1
    except (RuntimeError, OSError, ValueError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
