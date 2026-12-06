from __future__ import annotations

import os
import shutil
import signal
import subprocess
import time
from pathlib import Path

from . import config

SOURCE = Path(__file__).with_name("iosurface_host.c")


def ensure_host(cfg: dict | None = None) -> Path:
    """编译/复用 IOSurface 宿主小程序。"""
    cfg = cfg or config.load_config()
    config.ensure_dirs()
    target = config.BIN_DIR / "iosurface_host"
    if target.exists() and target.stat().st_mtime >= SOURCE.stat().st_mtime:
        return target
    clang = shutil.which("clang") or "/usr/bin/clang"
    if not Path(clang).exists():
        raise RuntimeError("需要 clang 编译 iosurface_host（安装 Xcode Command Line Tools）")
    proc = subprocess.run(
        [
            clang,
            "-O2",
            "-Wall",
            "-framework",
            "IOSurface",
            "-framework",
            "CoreFoundation",
            "-o",
            str(target),
            str(SOURCE),
        ],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"编译 iosurface_host 失败：{proc.stderr.strip()}")
    return target


def create_surface(width: int = 320, height: int = 180, cfg: dict | None = None):
    """启动宿主进程并返回 (process, surface_id)。"""
    host = ensure_host(cfg)
    proc = subprocess.Popen(
        [str(host), str(width), str(height)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
        close_fds=True,
    )
    deadline = time.time() + 5
    while time.time() < deadline:
        line = proc.stdout.readline().strip()
        if line.isdigit():
            return proc, int(line)
        if proc.poll() is not None:
            break
    try:
        proc.kill()
    except OSError:
        pass
    raise RuntimeError("IOSurface 宿主启动失败")


def stop_surface(proc) -> None:
    if proc is None:
        return
    try:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()
    except OSError:
        pass


def kill_orphans() -> list[int]:
    """杀掉不属于当前 daemon 的 IOSurface 宿主（仅在确认没有引擎运行时调用）。"""
    try:
        out = subprocess.check_output(
            ["pgrep", "-f", "OpenMuMu/bin/iosurface_host"], text=True, timeout=5
        )
    except subprocess.SubprocessError:
        return []
    pids = [int(x) for x in out.split() if x.isdigit() and int(x) != os.getpid()]
    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
    return pids
