import hashlib
import plistlib
import struct
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from openmumu import compat


def make_fp(**overrides):
    fp = {
        "profile_id": "p1",
        "mumu_version": "1.9.8",
        "engine_version": "1.9.8",
        "engine_sha256": "engine",
        "manager_sha256": "manager",
        "arch": "arm64",
        "macos": "26.5",
        "resources_ok": True,
        "missing_resources": [],
        "token_salt": "qe82",
        "token_key_ready": True,
        "platform_uuid_ready": True,
        "vm_schema_ok": True,
        "vm_schema_missing": [],
        "instances_count": 2,
        "engine_exists": True,
        "manager_exists": True,
    }
    fp.update(overrides)
    return fp


MANIFEST = {
    "versions": {
        "1.9.8": {
            "status": "verified",
            "capabilities": ["launch", "boot", "screenshot"],
            "engine_api": ["/api/player/authentication"],
        }
    }
}


def make_state(caps=None, probed=False):
    return {
        "profiles": {
            "p1": {
                "capabilities": caps or {},
                "probed_at": 1 if probed else None,
                "probe_index": 1,
                "probe_failures": {},
                "last_launch": {},
                "unknown_endpoints": [],
            },
            "p2": {
                "capabilities": caps or {},
                "probed_at": 1 if probed else None,
                "probe_index": 1,
                "probe_failures": {},
                "last_launch": {},
                "unknown_endpoints": [],
            },
        }
    }


def all_core_ok():
    return {name: {"ok": True} for name in compat.CORE_CAPABILITIES}


class CompatTest(unittest.TestCase):
    def test_verified_version(self):
        ev = compat.evaluate(make_fp(), MANIFEST, {"profiles": {}})
        self.assertEqual(ev["level"], "verified")
        self.assertEqual(ev["capabilities"]["screenshot"], "supported")

    def test_unknown_version(self):
        ev = compat.evaluate(
            make_fp(mumu_version="9.9.9", profile_id="p2"),
            MANIFEST,
            {"profiles": {}},
        )
        self.assertEqual(ev["level"], "unverified")
        self.assertIn("不在已验证清单", " ".join(ev["reasons"]))

    def test_missing_engine_is_incompatible(self):
        ev = compat.evaluate(
            make_fp(engine_exists=False), MANIFEST, {"profiles": {}}
        )
        self.assertEqual(ev["level"], "incompatible")

    def test_probe_upgrades_unknown_version(self):
        ev = compat.evaluate(
            make_fp(mumu_version="9.9.9", profile_id="p2"),
            MANIFEST,
            make_state(all_core_ok(), probed=True),
        )
        self.assertEqual(ev["level"], "compatible")

    def test_probe_failure_is_partial(self):
        caps = all_core_ok()
        caps["ui"] = {"ok": False, "detail": "no xml"}
        ev = compat.evaluate(
            make_fp(), MANIFEST, make_state(caps, probed=True)
        )
        self.assertEqual(ev["level"], "partial")
        self.assertIn("ui", " ".join(ev["reasons"]))


class ManifestHashTest(unittest.TestCase):
    def test_patched_engine_text_hash_matches_manifest(self):
        manifest = compat.load_manifest()
        entry = manifest["versions"]["1.9.8"]
        fp = make_fp(
            mumu_version="1.9.8",
            engine_sha256="resigned-file-hash",
            engine_text_sha256=entry["engine_text_sha256_patched"],
            manager_sha256=entry["manager_sha256"],
        )
        ev = compat.evaluate(fp, manifest, {"profiles": {}})
        self.assertEqual(ev["level"], "verified")
        self.assertEqual(ev["reasons"], [])

    def test_original_engine_text_hash_warns_about_auth_patch(self):
        manifest = compat.load_manifest()
        entry = manifest["versions"]["1.9.8"]
        fp = make_fp(
            mumu_version="1.9.8",
            engine_sha256="original-file-hash",
            engine_text_sha256=entry["engine_text_sha256_original"],
        )
        ev = compat.evaluate(fp, manifest, {"profiles": {}})
        self.assertEqual(ev["level"], "compatible")
        self.assertIn("认证补丁", " ".join(ev["reasons"]))


class TextHashTest(unittest.TestCase):
    def test_hashes_text_section(self):
        code = b"\x60\x00\x80\x52\xc0\x03\x5f\xd6" * 4
        # mach_header_64 为 32 字节；构造一个仅含 __TEXT,__text 的 section_64。
        section = bytearray(80)
        section[0:16] = b"__text".ljust(16, b"\0")
        section[16:32] = b"__TEXT".ljust(16, b"\0")
        struct.pack_into("<QQ", section, 32, 0x100003530, len(code))
        struct.pack_into("<I", section, 48, 32 + 72 + 80)
        command = struct.pack("<II", 0x19, 72 + 80)
        command += b"__TEXT".ljust(16, b"\0")
        command += struct.pack("<QQQQ", 0x100000000, 0x1000, 0, 0x1000)
        command += struct.pack("<IIII", 5, 5, 1, 0)
        command += bytes(section)
        header = struct.pack("<IiiIIIII", 0xFEEDFACF, 0x0100000C, 0, 2, 1, len(command), 0, 0)
        blob = header + command + code
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "MuMuEmulator"
            path.write_bytes(blob)
            self.assertEqual(
                compat.text_section_sha256(path),
                hashlib.sha256(code).hexdigest(),
            )


class FingerprintManagerTest(unittest.TestCase):
    def test_engine_version_fallback_without_manager(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            engine_app = root / "MuMuEmulator-1.9.8-open.app"
            engine_binary = engine_app / "Contents/MacOS/MuMuEmulator"
            engine_binary.parent.mkdir(parents=True)
            engine_binary.write_bytes(b"engine")
            (engine_app / "Contents/Info.plist").write_bytes(
                plistlib.dumps({"CFBundleShortVersionString": "1.9.8"})
            )
            resources = engine_app / "Contents/Resources/vms.bundle/Contents/Resources"
            resources.mkdir(parents=True)
            (resources / "system.qcow2").write_bytes(b"system")
            (resources / "data.qcow2.gz").write_bytes(b"data")
            qemu = engine_app / "Contents/MacOS/qemu"
            qemu.mkdir(parents=True)
            (qemu / "libqemu-aarch64-softmmu.dylib").write_bytes(b"qemu")
            (engine_app / "Contents/MacOS/tools").mkdir(parents=True)
            (engine_app / "Contents/MacOS/tools/adb").write_bytes(b"adb")
            cfg = {
                "manager_app": None,
                "engine_app": str(engine_app),
                "engine": str(engine_binary),
                "adb": str(engine_app / "Contents/MacOS/tools/adb"),
                "token_salt": "qe82",
            }
            with mock.patch.object(compat.instances, "discover", return_value={}), \
                 mock.patch.object(compat, "_sha256", return_value=None), \
                 mock.patch.object(compat, "text_section_sha256", return_value="patched"):
                fp = compat.fingerprint(cfg)
            self.assertEqual(fp["mumu_version"], "1.9.8")
            manifest = compat.load_manifest()
            manifest["versions"]["1.9.8"]["engine_text_sha256_patched"] = "patched"
            ev = compat.evaluate(fp, manifest, {"profiles": {}})
            self.assertEqual(ev["level"], "verified")

    def test_reads_configured_manager_app(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manager_app = root / "MuMuPlayer-1.9.8.app"
            manager_binary = manager_app / "Contents/MacOS/MuMuPlayer"
            manager_binary.parent.mkdir(parents=True)
            manager_binary.write_bytes(b"manager")
            (manager_app / "Contents/Info.plist").write_bytes(
                plistlib.dumps({"CFBundleShortVersionString": "1.9.8"})
            )
            engine_app = root / "MuMuEmulator.app"
            engine_binary = engine_app / "Contents/MacOS/MuMuEmulator"
            engine_binary.parent.mkdir(parents=True)
            engine_binary.write_bytes(b"engine")
            cfg = {
                "manager_app": str(manager_app),
                "engine_app": str(engine_app),
                "engine": str(engine_binary),
                "adb": str(engine_app / "Contents/MacOS/tools/adb"),
                "token_salt": "qe82",
            }
            with mock.patch.object(compat.instances, "discover", return_value={}), \
                 mock.patch.object(compat, "_sha256", return_value="hash"):
                fp = compat.fingerprint(cfg)
            self.assertEqual(fp["mumu_version"], "1.9.8")
            self.assertEqual(fp["manager_sha256"], "hash")


if __name__ == "__main__":
    unittest.main()
