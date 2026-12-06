import hashlib
import tempfile
import unittest
from pathlib import Path

from openmumu import engine


# 逆向自 MuMuEmulator 1.9.8。地址为虚拟地址（__TEXT vmaddr=0x100000000），
# 在该版本中恰好等于文件偏移。
PATCHES = [
    (0x139BFC, bytes.fromhex("61000054"), bytes.fromhex("03000014")),
    (0x13A51C, bytes.fromhex("80050054"), bytes.fromhex("1F2003D5")),
    (0x13A580, bytes.fromhex("61020054"), bytes.fromhex("1F2003D5")),
    (
        0x6CD184,
        bytes.fromhex("FC6FBCA9F65701A9"),
        bytes.fromhex("60008052C0035FD6"),
    ),
]


def original_blob():
    size = max(offset + len(old) for offset, old, _ in PATCHES)
    data = bytearray(size)
    for offset, old, _ in PATCHES:
        data[offset : offset + len(old)] = old
    return bytes(data)


class AuthPatchTest(unittest.TestCase):
    def test_patch_writes_exact_instructions(self):
        source = original_blob()
        patched = engine.apply_auth_patch(source, expected_sha256=None)
        for offset, old, new in PATCHES:
            self.assertEqual(patched[offset : offset + len(new)], new)
            self.assertNotEqual(patched[offset : offset + len(old)], old)
        self.assertEqual(len(patched), len(source))

    def test_patch_is_idempotent(self):
        once = engine.apply_auth_patch(original_blob(), expected_sha256=None)
        twice = engine.apply_auth_patch(once, expected_sha256=None)
        self.assertEqual(twice, once)

    def test_rejects_unexpected_binary(self):
        broken = bytearray(original_blob())
        broken[0x139BFC] ^= 0xFF
        with self.assertRaises(engine.EnginePatchError):
            engine.apply_auth_patch(bytes(broken), expected_sha256=None)

    def test_patch_status(self):
        source = original_blob()
        self.assertEqual(engine.auth_patch_status(source), "original")
        patched = engine.apply_auth_patch(source, expected_sha256=None)
        self.assertEqual(engine.auth_patch_status(patched), "patched")
        broken = bytearray(source)
        broken[PATCHES[0][0]] ^= 0xFF
        self.assertEqual(engine.auth_patch_status(bytes(broken)), "unknown")


class Engine1106Test(unittest.TestCase):
    def test_1106_patch_writes_bypass_and_true_return(self):
        blob = bytearray(0x1489D4)
        blob[0x148964:0x148968] = bytes.fromhex("61000054")
        blob[0x1489D0:0x1489D4] = bytes.fromhex("E0179F1A")
        patched = engine.apply_auth_patch(
            bytes(blob),
            expected_sha256=None,
            patches=engine.AUTH_PATCHES_1106,
        )
        self.assertEqual(patched[0x148964:0x148968], bytes.fromhex("03000014"))
        self.assertEqual(patched[0x1489D0:0x1489D4], bytes.fromhex("20008052"))

    def test_selects_profile_matching_instance_data_version(self):
        cfg = {
            "engine": "/engines/1.9.8/MuMuEmulator",
            "engine_app": "/engines/1.9.8.app",
            "adb": "/engines/1.9.8/adb",
            "engines": {
                "1.10.6": {
                    "engine": "/engines/1.10.6/MuMuEmulator",
                    "engine_app": "/engines/1.10.6.app",
                    "adb": "/engines/1.10.6/adb",
                }
            },
        }
        selected = engine.engine_config_for_data_version(cfg, "1.10.6")
        self.assertEqual(selected["engine"], "/engines/1.10.6/MuMuEmulator")
        self.assertEqual(selected["engine_app"], "/engines/1.10.6.app")
        self.assertEqual(cfg["engine"], "/engines/1.9.8/MuMuEmulator")
        fallback = engine.engine_config_for_data_version(cfg, "1.9.8")
        self.assertEqual(fallback["engine"], "/engines/1.9.8/MuMuEmulator")


class PrepareEngineTest(unittest.TestCase):
    def test_prepare_copies_signs_and_updates_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source_app = root / "MuMuPlayer-1.9.8.app"
            engine_app = source_app / "Contents/MacOS/MuMuEmulator.app"
            binary = engine_app / "Contents/MacOS/MuMuEmulator"
            binary.parent.mkdir(parents=True)
            original = original_blob()
            binary.write_bytes(original)
            (engine_app / "Contents/Info.plist").write_bytes(
                b"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict><key>CFBundleShortVersionString</key><string>1.9.8</string></dict></plist>
"""
            )
            target_root = root / "open"
            cfg = {
                "engine_app": str(engine_app),
                "engine": str(binary),
                "adb": str(binary.parent / "tools/adb"),
            }
            calls = []

            def fake_sign(app, entitlements):
                calls.append((Path(app), Path(entitlements)))

            def fake_entitlements(app, destination):
                destination.write_bytes(
                    b'<?xml version="1.0" encoding="UTF-8"?>'
                    b'<plist version="1.0"><dict/></plist>'
                )

            prepared = engine.prepare_open_engine(
                cfg,
                target_root=target_root,
                sign_func=fake_sign,
                entitlements_func=fake_entitlements,
                expected_sha256=False,
                version="1.9.8",
            )
            self.assertEqual(prepared, target_root / "MuMuEmulator-1.9.8-open.app")
            self.assertEqual(
                engine.auth_patch_status(
                    (prepared / "Contents/MacOS/MuMuEmulator").read_bytes()
                ),
                "patched",
            )
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0][0].name, prepared.name)
            self.assertNotEqual(calls[0][0], prepared)
            self.assertTrue(calls[0][1].exists())
            self.assertEqual(cfg["engine_app"], str(prepared))
            self.assertEqual(
                cfg["engine"], str(prepared / "Contents/MacOS/MuMuEmulator")
            )
            self.assertEqual(cfg["adb"], str(prepared / "Contents/MacOS/tools/adb"))
            self.assertEqual(cfg["manager_app"], str(source_app))

    def test_prepare_rejects_wrong_hash_before_copy(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            binary = root / "MuMuEmulator"
            binary.write_bytes(original_blob())
            app = root / "MuMuEmulator.app"
            binary.parent.mkdir(parents=True, exist_ok=True)
            # 直接构造 cfg 指向独立二进制；版本 info 缺失时应拒绝。
            cfg = {"engine": str(binary), "engine_app": str(app), "adb": ""}
            with self.assertRaises(engine.EnginePatchError):
                engine.prepare_open_engine(
                    cfg,
                    target_root=root / "open",
                    sign_func=lambda *_: self.fail("不应签名"),
                    expected_sha256="0" * 64,
                )


class ProcessParsingTest(unittest.TestCase):
    def test_recognizes_renamed_open_engine(self):
        text = (
            "71912 /Users/example/Library/Application Support/OpenMuMu/engines/"
            "MuMuEmulator-1.9.8-open.app/Contents/MacOS/MuMuEmulator "
            "--index 4 --thumbnail_surface 92 --user_id openmumu --a token --sp 20000\n"
            "72000 /Applications/MuMuPlayer.app/Contents/MacOS/MuMuEmulator.app/"
            "Contents/MacOS/MuMuEmulator --index 2 --sp 20000\n"
            "73000 grep MuMuEmulator\n"
        )
        self.assertEqual(
            engine.parse_engine_process_list(text),
            [(71912, 4), (72000, 2)],
        )


if __name__ == "__main__":
    unittest.main()
