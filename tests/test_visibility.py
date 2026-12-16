import unittest
from unittest import mock

from openmumu import engine


class VisibilityTest(unittest.TestCase):
    def test_show_raises_and_focuses_process(self):
        with mock.patch.object(engine, "pid_alive", return_value=True), mock.patch(
            "subprocess.run"
        ) as run:
            engine.set_visible(1234, True)
        script = run.call_args.args[0][-1]
        self.assertIn("set visible to true", script)
        self.assertIn("set frontmost to true", script)

    def test_hide_does_not_focus_process(self):
        with mock.patch.object(engine, "pid_alive", return_value=True), mock.patch(
            "subprocess.run"
        ) as run:
            engine.set_visible(1234, False)
        script = run.call_args.args[0][-1]
        self.assertIn("set visible of", script)
        self.assertNotIn("frontmost", script)


if __name__ == "__main__":
    unittest.main()
