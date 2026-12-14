import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import zipfile
from unittest.mock import patch

from scripts.build_scf_bundle import REQUIRED, build, tracked_source


class ScfBundleTests(unittest.TestCase):
    def test_bundle_contains_current_entrypoints_and_no_local_data(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            dependency = root / "deps" / "example_dependency"
            dependency.mkdir(parents=True)
            (dependency / "__init__.py").write_text("VERSION = 1\n")
            output = root / "candidate.zip"
            build(root / "deps", output)
            with zipfile.ZipFile(output) as archive:
                names = set(archive.namelist())
                self.assertTrue(REQUIRED.issubset(names))
                self.assertIn("example_dependency/__init__.py", names)
                self.assertFalse(any(name.startswith(("data/", "tests/", ".git/")) for name in names))
                self.assertFalse(any(name.endswith((".db", ".zip")) for name in names))
                manifest = json.loads(archive.read("bundle-manifest.json"))
                self.assertIn("intent_http_entrypoint.py", manifest["source_sha256"])
                self.assertIn("source_catalog.py", manifest["source_sha256"])
                self.assertEqual(len(manifest["source_commit"]), 40)
            subprocess.run([sys.executable, "-I", "-c",
                            "import sys; sys.path.insert(0, sys.argv[1]); "
                            "from source_catalog import model_source; "
                            "assert model_source({'source_id': 'S1'}) == {'source_id': 'S1'}",
                            str(output)], check=True)

    def test_bundle_refuses_an_untracked_source_catalog(self):
        tracked = "\0".join(sorted(REQUIRED - {"source_catalog.py"})).encode() + b"\0"
        with patch("scripts.build_scf_bundle.subprocess.check_output", return_value=tracked):
            with self.assertRaisesRegex(RuntimeError, "SCF source is incomplete: source_catalog.py"):
                tracked_source()


if __name__ == "__main__": unittest.main()
