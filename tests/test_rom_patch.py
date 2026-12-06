import tempfile
import unittest
from pathlib import Path

from openmumu import rom_patch


class RawImagePatchTest(unittest.TestCase):
    def make_image(self, duplicated: bool = False) -> bytes:
        data = bytearray(b"\x5a" * 4096)
        for spec in rom_patch.PATCHES:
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


if __name__ == "__main__":
    unittest.main()
