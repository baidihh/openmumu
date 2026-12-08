import tempfile
import unittest
from pathlib import Path

from openmumu import rom_patch


class RawImagePatchTest(unittest.TestCase):
    def make_image(self, duplicated: bool = False) -> bytes:
        data = bytearray(b"\x5a" * 4096)
        for spec in rom_patch.PATCHES:
            for _ in range(int(spec.get("expected_total", 1))):
                data.extend(spec["old"])
                data.extend(b"\xa5" * 32)
        data.extend(rom_patch.ODSIGN_OLD)
        data.extend(b"/proc/sysrq-trigger\0")
        if duplicated:
            data.extend(rom_patch.PATCHES[0]["old"])
        return bytes(data)

    def test_applies_each_patch_and_is_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            image = Path(tmp) / "system.raw"
            image.write_bytes(self.make_image())

            first = rom_patch.patch_raw_image(image)
            self.assertTrue(first["changed"])
            self.assertEqual(
                [item["state"] for item in first["patches"][:3]],
                ["patched", "patched", "patched"],
            )
            patched = image.read_bytes()
            for spec in rom_patch.PATCHES:
                self.assertIn(spec["new"], patched)
                self.assertNotIn(spec["old"], patched)

            second = rom_patch.patch_raw_image(image)
            self.assertFalse(second["changed"])
            self.assertEqual(
                [item["state"] for item in second["patches"][:3]],
                ["already_patched"] * 3,
            )
            self.assertEqual(image.read_bytes(), patched)

    def test_ambiguous_window_is_rejected_without_writes(self):
        original = self.make_image(duplicated=True)
        with tempfile.TemporaryDirectory() as tmp:
            image = Path(tmp) / "system.raw"
            image.write_bytes(original)
            with self.assertRaises(rom_patch.RomPatchError):
                rom_patch.patch_raw_image(image)
            self.assertEqual(image.read_bytes(), original)

    def test_overlapping_shared_window_patches_all_copies(self):
        vold = next(
            spec
            for spec in rom_patch.PATCHES
            if spec["name"] == "vold-disable-punish-process"
        )
        media = next(
            spec
            for spec in rom_patch.PATCHES
            if spec["name"] == "mediaserver-disable-punish-process"
        )
        # 全新镜像中 vold 尚未打补丁，其函数后半段与 mediaserver 窗口重叠。
        self.assertEqual(vold["old"][16:], media["old"][: len(vold["old"]) - 16])
        data = bytearray(b"\x5a" * 4096)
        for spec in rom_patch.PATCHES:
            if spec["name"] in (vold["name"], media["name"]):
                continue
            for _ in range(int(spec.get("expected_total", 1))):
                data.extend(spec["old"])
                data.extend(b"\xa5" * 32)
        data.extend(vold["old"][:16] + media["old"])
        data.extend(b"\xa5" * 32)
        data.extend(media["old"])
        data.extend(rom_patch.ODSIGN_OLD)
        data.extend(b"/proc/sysrq-trigger\0")
        with tempfile.TemporaryDirectory() as tmp:
            image = Path(tmp) / "system.raw"
            image.write_bytes(bytes(data))
            result = rom_patch.patch_raw_image(image)
            self.assertTrue(result["changed"])
            patched = image.read_bytes()
            self.assertNotIn(vold["old"], patched)
            self.assertNotIn(media["old"], patched)
            self.assertEqual(patched.count(media["new"]), 2)


if __name__ == "__main__":
    unittest.main()
