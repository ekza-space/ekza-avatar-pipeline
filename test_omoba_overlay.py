import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from omoba import omoba_import, stage_omoba


class OverlayTests(unittest.TestCase):
    def test_new_avatar_shares_base_and_does_not_replace_stock_assets(self):
        asset = omoba_import({"id": "pilot", "name": "Pilot", "class": "warrior"})
        with TemporaryDirectory() as scratch:
            root = Path(scratch)
            base = root / "base"
            avatars = base / "avatars"
            avatars.mkdir(parents=True)
            (base / "motions").mkdir()
            (avatars / "stock.glb").write_bytes(b"stock")
            index = avatars / "manifest.json"
            original = {"avatars": [{"slug": "stock"}]}
            index.write_text(json.dumps(original), encoding="utf-8")
            job = root / "job with spaces"
            (job / "pilot").mkdir(parents=True)
            (job / asset["model"]).write_bytes(b"fixture model")
            (job / asset["preview"]).write_bytes(b"fixture preview")

            stage_omoba(base, job, asset, "Test Author")

            overlay = job / "omoba-assets"
            new = json.loads((overlay / "avatars" / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual([row["slug"] for row in new["avatars"]], ["stock", "avatar-pilot"])
            self.assertEqual((overlay / "avatars" / "avatar-pilot.glb").read_bytes(), b"fixture model")
            self.assertEqual((overlay / "avatars" / "stock.glb").read_bytes(), b"stock")
            self.assertEqual(json.loads(index.read_text(encoding="utf-8")), original)
            self.assertTrue((overlay / "motions").is_symlink())
            self.assertIn("'" + str(overlay) + "'", (job / "omoba-env.sh").read_text(encoding="utf-8"))

            (avatars / "avatar-pilot.glb").touch()
            with self.assertRaisesRegex(ValueError, "already exists"):
                stage_omoba(base, root / "another", asset, "Test Author")


if __name__ == "__main__":
    unittest.main()
