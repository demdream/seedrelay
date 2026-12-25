"""Filesystem counterexample, NOT an Arr/PIM end-to-end acceptance test.

Reproduces the folder-delete operation in Arr's pinned upstream sources.
All files are synthetic and restricted to TemporaryDirectory.
"""

import os
import shutil
import tempfile
import unittest
from pathlib import Path


class AdjacentPinRisk(unittest.TestCase):
    def test_unlink_upgrade_preserves_pin_but_recursive_deletion_breaks_all_seeds(self):
        for relative in ("Movies/Film", "TV/Show/Season 1", "Kids/Film", "KidsTV/Show/Season 1"):
            with self.subTest(library=relative), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                folder = root / relative
                folder.mkdir(parents=True)
                media = folder / "media.mkv"
                media.write_bytes(b"old-release")
                pin = folder / (".pim-seed-" + "a" * 24 + ".keep")
                os.link(media, pin)
                self.assertEqual(media.stat().st_ino, pin.stat().st_ino)
                self.assertEqual(pin.stat().st_nlink, 2)
                seeds = [root / ("seed-" + str(i)) for i in range(3)]
                for seed in seeds:
                    seed.symlink_to(pin)
                media.unlink()
                media.write_bytes(b"new-release")
                for seed in seeds:
                    self.assertEqual(seed.read_bytes(), b"old-release")
                self.assertEqual(pin.stat().st_nlink, 1)
                # A read-only pin file does not prevent unlink via its writable parent.
                pin.chmod(0o444)
                shutil.rmtree(folder)
                for seed in seeds:
                    self.assertTrue(seed.is_symlink())
                    self.assertFalse(seed.exists())

    def test_recycle_folder_also_breaks_absolute_symlink(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            folder = root / "Movie"
            folder.mkdir()
            media = folder / "media.mkv"
            media.write_bytes(b"old-release")
            pin = folder / ".pim-seed-test.keep"
            os.link(media, pin)
            seed = root / "download"
            seed.symlink_to(pin)
            folder.rename(root / "Recycle")
            self.assertTrue(seed.is_symlink())
            self.assertFalse(seed.exists())
            self.assertEqual((root / "Recycle" / pin.name).read_bytes(), b"old-release")
