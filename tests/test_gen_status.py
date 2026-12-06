import importlib.util
import pathlib
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location(
    "gen_status", pathlib.Path(__file__).resolve().parents[1] / "gen-status.py"
)
gen = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gen)


class AppSnapshotTests(unittest.TestCase):
    def test_failed_required_query_preserves_previous_snapshot(self):
        with tempfile.TemporaryDirectory() as directory:
            snapshot = pathlib.Path(directory) / "apps.json"
            snapshot.write_text('{"apps":[{"name":"existing"}]}')
            before = snapshot.read_bytes()
            for failed_query in range(4):
                responses = [{"items": []}] * 4
                responses[failed_query] = None
                with self.subTest(query=failed_query):
                    with patch.object(gen, "OUT_APPS", snapshot), patch.object(
                        gen, "kc_json", side_effect=iter(responses + [{"items": []}] * 16)
                    ), patch.object(gen, "kc_text", return_value=""):
                        with self.assertRaises(RuntimeError):
                            gen.build_apps()
                    self.assertEqual(snapshot.read_bytes(), before)

    def test_successful_empty_inventory_replaces_previous_snapshot(self):
        with tempfile.TemporaryDirectory() as directory:
            snapshot = pathlib.Path(directory) / "apps.json"
            with patch.object(gen, "OUT_APPS", snapshot), patch.object(
                gen, "kc_json", return_value={"items": []}
            ), patch.object(gen, "kc_text", return_value=""):
                self.assertEqual(gen.build_apps(), 0)
            self.assertIn('"apps":[]', snapshot.read_text().replace(" ", ""))
