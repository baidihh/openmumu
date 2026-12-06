from __future__ import annotations

import shlex
import subprocess
import time
from pathlib import Path


class AdbError(RuntimeError):
    pass


class Adb:
    KEYCODES = {
        "home": 3,
        "back": 4,
        "recent": 187,
        "menu": 82,
        "power": 26,
        "volume_up": 24,
        "volume_down": 25,
        "enter": 66,
        "delete": 67,
        "escape": 111,
        "tab": 61,
        "space": 62,
        "wakeup": 224,
        "sleep": 223,
    }

    def __init__(self, path: str):
        self.path = path

    @property
    def serial(self) -> str:
        raise AttributeError("use serial_for(port)")

    def serial_for(self, port: int) -> str:
        return f"127.0.0.1:{port}"

    def command(self, port: int, args: list[str]) -> list[str]:
        return [self.path, "-s", self.serial_for(port), *args]

    def _run(self, args: list[str], timeout: float = 60) -> subprocess.CompletedProcess:
        try:
            return subprocess.run(
                [self.path, *args], capture_output=True, timeout=timeout
            )
        except subprocess.TimeoutExpired as exc:
            raise AdbError(f"adb 超时：{' '.join(args)}") from exc

    def passthrough(self, port: int, args: list[str]) -> int:
        try:
            proc = subprocess.run(self.command(port, args))
            return proc.returncode
        except KeyboardInterrupt:
            return 130
        except OSError as exc:
            raise AdbError(f"无法执行 adb：{exc}") from exc

    def connect(self, port: int, timeout: float = 30) -> None:
        serial = self.serial_for(port)
        self._run(["connect", serial], timeout=10)
        deadline = time.time() + timeout
        while time.time() < deadline:
            proc = self._run(["-s", serial, "get-state"], timeout=5)
            state = proc.stdout.decode("utf-8", "replace").strip()
            if state == "device":
                return
            time.sleep(0.3)
        raise AdbError(f"adb 设备未就绪：{serial}")

    def _reconnect(self, port: int) -> None:
        serial = self.serial_for(port)
        self._run(["disconnect", serial], timeout=10)
        self._run(["connect", serial], timeout=10)

    def shell(self, port: int, command: str, timeout: float = 60) -> str:
        args = ["-s", self.serial_for(port), "shell", command]
        proc = self._run(args, timeout=timeout)
        combined = proc.stdout + proc.stderr
        if proc.returncode != 0 and any(
            marker in combined.lower()
            for marker in (b"offline", b"not found", b"closed")
        ):
            self._reconnect(port)
            proc = self._run(args, timeout=timeout)
        out = proc.stdout.decode("utf-8", "replace")
        err = proc.stderr.decode("utf-8", "replace")
        return out + err

    def shell_rc(self, port: int, command: str, timeout: float = 120):
        wrapped = f"{command}; echo __RC:$?"
        text = self.shell(port, wrapped, timeout=timeout)
        code = None
        lines = text.splitlines()
        if lines and lines[-1].startswith("__RC:"):
            try:
                code = int(lines[-1].split(":", 1)[1])
            except ValueError:
                code = None
            text = "\n".join(lines[:-1])
        return code, text

    def wait_boot(self, port: int, timeout: float = 180) -> bool:
        self.connect(port, timeout=30)
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                value = self.shell(
                    port, "getprop sys.boot_completed", timeout=5
                ).strip()
                if value == "1":
                    return True
            except AdbError:
                pass
            time.sleep(1.0)
        return False

    def reboot_powerdown(self, port: int) -> None:
        try:
            self._run(
                ["-s", self.serial_for(port), "shell", "reboot", "-p"], timeout=5
            )
        except AdbError:
            pass

    def install(self, port: int, apk: str, reinstall: bool = True) -> tuple[bool, str]:
        args = ["-s", self.serial_for(port), "install"]
        if reinstall:
            args.append("-r")
        args.append(str(apk))
        proc = self._run(args, timeout=300)
        out = (proc.stdout + proc.stderr).decode("utf-8", "replace").strip()
        return proc.returncode == 0 and "Success" in out, out

    def uninstall(self, port: int, package: str) -> tuple[bool, str]:
        proc = self._run(
            ["-s", self.serial_for(port), "uninstall", package], timeout=120
        )
        out = (proc.stdout + proc.stderr).decode("utf-8", "replace").strip()
        return "Success" in out, out

    def package_installed(self, port: int, package: str) -> bool:
        out = self.shell(port, f"pm list packages {shlex.quote(package)}", timeout=20)
        return f"package:{package}" in out

    def third_party_packages(self, port: int) -> set[str]:
        out = self.shell(port, "pm list packages -3", timeout=20)
        return {
            line.split(":", 1)[1].strip()
            for line in out.splitlines()
            if line.startswith("package:") and ":" in line
        }

    def start_app(self, port: int, package: str) -> str:
        resolved = self.shell(
            port, f"cmd package resolve-activity --brief {shlex.quote(package)}", timeout=20
        )
        activity = None
        for line in resolved.splitlines():
            line = line.strip()
            if "/" in line and not line.startswith("priority"):
                activity = line
        if activity:
            return self.shell(port, f"am start -n {shlex.quote(activity)}", timeout=30)
        return self.shell(
            port,
            f"monkey -p {shlex.quote(package)} -c android.intent.category.LAUNCHER 1",
            timeout=30,
        )

    def force_stop(self, port: int, package: str) -> str:
        return self.shell(port, f"am force-stop {shlex.quote(package)}", timeout=20)

    def screenshot(self, port: int) -> bytes:
        proc = self._run(
            ["-s", self.serial_for(port), "exec-out", "screencap", "-p"], timeout=30
        )
        data = proc.stdout
        if not data.startswith(b"\x89PNG"):
            raise AdbError(
                "截图失败：" + proc.stderr.decode("utf-8", "replace")[:200]
            )
        return data

    def ui_dump(self, port: int) -> str:
        candidates = ["/sdcard/window_dump.xml", "/data/local/tmp/window_dump.xml"]
        for remote in candidates:
            self.shell(port, f"uiautomator dump {remote}", timeout=30)
            xml = self.shell(port, f"cat {remote}", timeout=20)
            if "<hierarchy" in xml:
                return xml
        raise AdbError("uiautomator dump 未产生有效 XML")

    def tap(self, port: int, x: int, y: int) -> str:
        return self.shell(port, f"input tap {int(x)} {int(y)}", timeout=15)

    def swipe(self, port: int, x1: int, y1: int, x2: int, y2: int, duration_ms: int = 300) -> str:
        return self.shell(
            port,
            f"input swipe {int(x1)} {int(y1)} {int(x2)} {int(y2)} {int(duration_ms)}",
            timeout=20,
        )

    def text(self, port: int, text: str) -> str:
        safe = text.replace(" ", "%s")
        return self.shell(port, f"input text {shlex.quote(safe)}", timeout=20)

    def key(self, port: int, key: str) -> str:
        code = self.KEYCODES.get(str(key).lower())
        if code is None:
            if str(key).isdigit():
                code = int(key)
            else:
                raise AdbError(f"未知按键：{key}")
        return self.shell(port, f"input keyevent {code}", timeout=15)

    def push(self, port: int, local: str, remote: str) -> str:
        proc = self._run(
            ["-s", self.serial_for(port), "push", local, remote], timeout=300
        )
        return (proc.stdout + proc.stderr).decode("utf-8", "replace")

    def pull(self, port: int, remote: str, local: str) -> str:
        proc = self._run(
            ["-s", self.serial_for(port), "pull", remote, local], timeout=300
        )
        return (proc.stdout + proc.stderr).decode("utf-8", "replace")

    def logcat(self, port: int, lines: int = 200) -> str:
        return self.shell(port, f"logcat -d -t {int(lines)}", timeout=30)
