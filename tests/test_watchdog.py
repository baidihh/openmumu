import unittest
from unittest import mock

from openmumu import watchdog


class WatchdogTest(unittest.TestCase):
    def test_missing_instance_is_unhealthy(self):
        with mock.patch.object(
            watchdog.instances, "bundle_for_index", return_value=None
        ):
            ok, detail = watchdog.check_health(9999)
        self.assertFalse(ok)
        self.assertIn("不存在", detail)

    def test_once_reports_failure_without_recovering_below_threshold(self):
        with mock.patch.object(
            watchdog, "check_health", return_value=(False, "adb 超时")
        ), mock.patch.object(watchdog, "recover") as recover:
            code = watchdog.run(4, once=True, failures=2)
        self.assertEqual(code, 1)
        recover.assert_not_called()

    def test_framework_focus_detection(self):
        adb = mock.Mock()
        adb.shell.return_value = "  mCurrentFocus=null\n"
        with mock.patch.object(watchdog, "_adb_for", return_value=(adb, 16512)):
            ok, detail = watchdog.check_framework(4)
        self.assertFalse(ok)
        self.assertIn("无焦点", detail)
        adb.shell.return_value = (
            "  mCurrentFocus=Window{1 u0 app.lawnchair/.LawnchairLauncher}\n"
        )
        with mock.patch.object(watchdog, "_adb_for", return_value=(adb, 16512)):
            ok, _ = watchdog.check_framework(4)
        self.assertTrue(ok)

    def test_framework_failure_restarts_health_before_vm(self):
        with mock.patch.object(
            watchdog, "check_health", return_value=(True, "ok")
        ), mock.patch.object(
            watchdog, "check_framework", return_value=(False, "无焦点")
        ), mock.patch.object(
            watchdog, "recover_health", return_value=True
        ) as health, mock.patch.object(watchdog, "recover") as recover:
            code = watchdog.run(4, once=True, failures=1)
        self.assertEqual(code, 0)
        health.assert_called_once_with(4)
        recover.assert_not_called()

    def test_engine_timeout_triggers_recovery(self):
        with mock.patch.object(
            watchdog, "check_health", return_value=(True, "ok")
        ), mock.patch.object(
            watchdog, "check_framework", return_value=(True, "ok")
        ), mock.patch.object(
            watchdog, "check_engine", return_value=(False, "__ping 超时")
        ), mock.patch.object(watchdog, "recover", return_value=True) as recover:
            code = watchdog.run(4, once=True, failures=1)
        self.assertEqual(code, 0)
        recover.assert_called_once_with(4)

    def test_check_engine_detects_recent_timeout(self):
        import tempfile
        from pathlib import Path
        from datetime import datetime

        with tempfile.TemporaryDirectory() as tmp:
            logs = Path(tmp) / "logs"
            logs.mkdir()
            stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            (logs / "console.log").write_text(
                f"{stamp} MuMuEmulator[1] [RenderBiz] system operation "
                "start id=1 name=__ping\n"
                f"{stamp} MuMuEmulator[1] [RenderBiz] system operation "
                "failed id=1 code=-6666 reason=timeout\n"
            )
            with mock.patch.object(
                watchdog.instances, "bundle_for_index", return_value=Path(tmp)
            ):
                ok, detail = watchdog.check_engine(4)
        self.assertFalse(ok)
        self.assertIn("timeout", detail)


if __name__ == "__main__":
    unittest.main()
