import subprocess
import unittest

from openmumu import adb, cli, engine


class AdbPortSelectionTest(unittest.TestCase):
    def test_rejects_unrelated_ports(self):
        self.assertIsNone(
            engine.select_owned_adb_port(
                owned={16512},
                requested=16448,
                configured=16448,
                ignore=set(),
            )
        )

    def test_accepts_plus_one_dynamic_port(self):
        self.assertEqual(
            engine.select_owned_adb_port(
                owned={16513},
                requested=16512,
                configured=16512,
                ignore=set(),
            ),
            16513,
        )

    def test_accepts_configured_owned_port(self):
        self.assertEqual(
            engine.select_owned_adb_port(
                owned={16449},
                requested=16448,
                configured=16449,
                ignore=set(),
            ),
            16449,
        )

    def test_ignores_non_adb_ports(self):
        self.assertIsNone(
            engine.select_owned_adb_port(
                owned={17472, 18496, 20000},
                requested=16448,
                configured=16448,
                ignore={17472, 18496, 20000},
            )
        )


class AdbRetryTest(unittest.TestCase):
    def test_shell_reconnects_after_offline(self):
        client = adb.Adb("/opt/mumu/adb")
        calls = []

        def fake_run(args, timeout=60):
            calls.append(list(args))
            if args[:2] == ["-s", "127.0.0.1:16513"] and args[2] == "shell":
                if not any(x[:2] == ["disconnect", "127.0.0.1:16513"] for x in calls):
                    return subprocess.CompletedProcess(args, 1, b"", b"adb: device offline\n")
                return subprocess.CompletedProcess(args, 0, b"uid=0(root)\n", b"")
            return subprocess.CompletedProcess(args, 0, b"", b"")

        client._run = fake_run
        output = client.shell(16513, "id")
        self.assertIn("uid=0(root)", output)
        self.assertTrue(any(x[:2] == ["disconnect", "127.0.0.1:16513"] for x in calls))
        self.assertTrue(any(x[:2] == ["connect", "127.0.0.1:16513"] for x in calls))


class AdbCommandTest(unittest.TestCase):
    def test_command_uses_dynamic_serial(self):
        client = adb.Adb("/opt/mumu/adb")
        self.assertEqual(
            client.command(16513, ["shell", "id"]),
            [
                "/opt/mumu/adb",
                "-s",
                "127.0.0.1:16513",
                "shell",
                "id",
            ],
        )

    def test_parser_keeps_original_adb_arguments(self):
        args = cli.build_parser().parse_args(["adb", "4", "shell", "id"])
        self.assertEqual(args.index, 4)
        self.assertEqual(args.adb_args, ["shell", "id"])


if __name__ == "__main__":
    unittest.main()
