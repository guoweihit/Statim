# SPDX-License-Identifier: GPL-3.0-or-later
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "analysis"))
from dataset import load_run
from runtime_identity import runtime_provenance, sha, source_identity


class RuntimeIdentityTests(unittest.TestCase):
    def test_exported_tree_includes_build_tools_and_version_inputs(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            before = source_identity(root)["simulation_inputs_sha256"]
            for name in ("VERSION", "src/ndnSIM/NFD/VERSION", "src/ndnSIM/ndn-cxx/VERSION",
                         "waf-tools/cflags.py", "bindings/python/wscript", "utils.py"):
                file = root / name
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_text("modified")
                after = source_identity(root)["simulation_inputs_sha256"]
                self.assertNotEqual(before, after, name)
                before = after
            (root / "waf-tools/cflags.pyc").write_bytes(b"interpreter cache")
            self.assertEqual(before, source_identity(root)["simulation_inputs_sha256"])

    def test_dependency_changes_identify_different_runtimes(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            binary = root / "target"
            binary.write_bytes(b"\x7fELF")
            lib = root / "ndn.so"
            lib.write_bytes(b"original")
            output = "libndn.so => {} (0x01)\n".format(lib).encode()
            with patch("runtime_identity.subprocess.check_output", return_value=output):
                first = runtime_provenance(root, {"grid": binary}, {})
                lib.write_bytes(b"modified")
                second = runtime_provenance(root, {"grid": binary}, {})
            self.assertEqual(first["targets"], second["targets"])
            self.assertNotEqual(first["libraries"], second["libraries"])
            self.assertEqual(second["libraries"][str(lib.resolve())], sha(lib))

    def test_verify_detects_changed_archived_library_record(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            record = root / "runtime-provenance.json"
            record.write_text(json.dumps({"targets": {}, "libraries": {"libndn.so": "first"}}))
            signature = sha(record)
            (root/"run-manifest.json").write_text(json.dumps({"jobs": [], "runtime_sha256": signature}))
            (root/"run-start.json").write_text(json.dumps({"runtime_sha256": signature}))
            record.write_text(json.dumps({"targets": {}, "libraries": {"libndn.so": "second"}}))
            with self.assertRaisesRegex(ValueError, "Runtime provenance"):
                load_run(root, verify=True)


if __name__ == "__main__":
    unittest.main()
