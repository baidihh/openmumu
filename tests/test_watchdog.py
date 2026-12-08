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


if __name__ == "__main__":
    unittest.main()
