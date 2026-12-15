"""Regression checks for image pinning, acquisition retries and source export validation."""
import gzip
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import control_delay_campaign as campaign
import prepare
import reproduce
from analysis import analyze_delay, summarize_delay
from run import CONTROL_IMAGE, DEVICE_IMAGE, ROOT, check_images, parse_cpus, select_attempt, sha, switch_recipe


def image_ids():
    return {name: "sha256:" + str(i) * 64 for i, name in enumerate(("control", "device", "endpoints"))}


class ReproducibilityTests(unittest.TestCase):
    def test_moved_attempt_without_a_receipt_cannot_disappear_on_resume(self):
        with tempfile.TemporaryDirectory() as temp:
            arm = Path(temp)
            first = arm/"attempt-01"
            first.mkdir()
            with ZipFile(first/"raw.zip", "w") as archive:
                archive.writestr("producer.jsonl", json.dumps(dict(event="reattach", trial=1, when=42)))
            second = arm/"attempt-02"
            second.mkdir()
            (second/"complete.json").write_text("{}")
            with self.assertRaisesRegex(ValueError, "cannot substitute"):
                select_attempt(arm)
            decision = dict(reason="verified loss of an independent capture", archive_sha256="incorrect")
            (first/"technical-exclusion.json").write_text(json.dumps(decision))
            with self.assertRaisesRegex(ValueError, "archive digest"):
                select_attempt(arm)
            decision["archive_sha256"] = sha(first/"raw.zip")
            (first/"technical-exclusion.json").write_text(json.dumps(decision))
            self.assertEqual(select_attempt(arm), (second, True))

    def test_standalone_summary_requires_checks_and_a_full_censoring_window(self):
        with tempfile.TemporaryDirectory() as temp:
            command = [sys.executable, "-B", "-O", str(ROOT/"summarize_delay.py"), temp]
            result = subprocess.run(command, capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("assertions enabled", result.stderr)
            for latency in ("", "10100"):
                row = dict(first_interest_ms=latency, ordinary_window_complete="0")
                with patch.object(summarize_delay, "read", side_effect=[[row], []]), \
                        patch.object(sys, "argv", ["summary", temp]), \
                        self.assertRaisesRegex(ValueError, "full workload window"):
                    summarize_delay.main()

    def test_first_arm_failure_defers_its_partner(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            modes = []
            ids = image_ids()
            row = dict(added_rtt_ms=100, pair=0, phase_ns=0, modes=["off","on"])

            def launch(args, check):
                dest = Path(args[4])
                dest.mkdir(parents=True)
                mode = args[args.index("--sweep-mode") + 1]
                modes.append(mode)
                if len(modes) == 1:
                    raise subprocess.CalledProcessError(1, args)
                (dest/"raw.zip").write_bytes(b"sample")
                settings = dict(control_rtt_ms=100, sweep_pair=0, sweep_mode=mode, cpus=None)
                (dest/"run-meta.json").write_text(json.dumps(dict(images=ids, args=settings)))
                (dest/"complete.json").write_text(json.dumps(dict(trials=1, archive_sha256=sha(dest/"raw.zip"))))

            with patch.object(campaign, "runtime_images", return_value=ids), \
                    patch.object(campaign, "local_files", return_value={}), \
                    patch.object(campaign, "randomized_pairs", return_value=[row]), \
                    patch.object(campaign, "docker", return_value="8"), \
                    patch.object(campaign.subprocess, "run", side_effect=launch), \
                    patch.object(sys, "argv", ["campaign", str(root/"build"), str(root/"out"), "--pairs-per-delay", "1"]):
                with self.assertRaisesRegex(RuntimeError, "incomplete starts"):
                    campaign.main()
                self.assertEqual(modes, ["off"])
                campaign.main()
            self.assertEqual(modes, ["off","off","on"])
            pair = root/"out/raw/rtt-0100/pair-00"
            attempts = [json.loads((pair / path / "attempt-timing.json").read_text()) for path in
                        ("off/attempt-01", "off/attempt-02", "on/attempt-01")]
            self.assertEqual([a["exit_code"] for a in attempts], [1, 0, 0])
            self.assertLessEqual(attempts[1]["finished_unix_ns"], attempts[2]["started_unix_ns"])

    def test_actual_order_of_selected_historical_and_new_arms(self):
        pair = dict(added_rtt_ms=100, pair=0, modes=["off","on"])
        design = dict(pairs=[pair])
        rows = [dict(added_rtt_ms=100, pair=0, enabled=i, attempt="attempt-01", trial_epoch_ms=t)
                for i,t in enumerate((200,100))]
        report, = analyze_delay.pair_chronology(design, rows)
        self.assertEqual((report["observed_first"], report["status"], report["schedule_start_difference_ms"]),
                         ("on", "reversed", -100))
        with self.assertRaisesRegex(ValueError, "order"):
            analyze_delay.pair_chronology(dict(design,enforce_pair_order=True), rows)
        rows[0]["trial_epoch_ms"] = 50
        report, = analyze_delay.pair_chronology(dict(design,enforce_pair_order=True), rows)
        self.assertEqual(report["status"], "as_planned")

    def test_cached_switch_records_its_build_inputs(self):
        with tempfile.TemporaryDirectory() as temp:
            inputs = Path(temp)
            manifest = inputs / "switch-recipe.sha256"
            source = ROOT / "containers" / "upstream"
            expected = {name: sha(source / name) for name in ("statim-lease.c", "build-inputs.sh")}
            lines = [digest + "  " + name for name, digest in expected.items()]
            manifest.write_text("\n".join(lines) + "\n")
            self.assertEqual(switch_recipe(inputs), expected)
            for invalid in ([lines[0]], [lines[0], lines[0]], [lines[1], "0" * 64 + "  statim-lease.c"]):
                manifest.write_text("\n".join(invalid) + "\n")
                with self.assertRaises(ValueError):
                    switch_recipe(inputs)

    def test_offline_legacy_image_consistency(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            out = root / "analysis"
            pair = dict(added_rtt_ms=100, pair=0, phase_ns=0, modes=["off", "on"])
            (root/"design.json").write_text(json.dumps(dict(
                fingerprints={}, pairs=[pair], controller_rtt_ms=[100], pairs_per_delay=1)))
            ids = {CONTROL_IMAGE: "sha256:"+"1"*64, DEVICE_IMAGE: "sha256:"+"2"*64}
            for mode in pair["modes"]:
                attempt = root/"raw"/"rtt-0100"/"pair-00"/mode/"attempt-01"
                attempt.mkdir(parents=True)
                (attempt/"run-meta.json").write_text(json.dumps({"images": ids}))
                (attempt/"complete.json").write_text("{}")

            def extract(attempt):
                mode = attempt.parent.name
                return [dict(added_rtt_ms=100, pair=0, enabled=int(mode=="on"), phase_ns=0,
                             start_id=mode, satisfied_4s=0)], []

            with patch.object(analyze_delay, "extract", side_effect=extract), \
                    patch.object(sys, "argv", ["analyze", str(root), str(out)]):
                analyze_delay.main()
                other = {**ids, DEVICE_IMAGE:"sha256:"+"f"*64}
                (attempt/"run-meta.json").write_text(json.dumps({"images": other}))
                with self.assertRaisesRegex(ValueError, "image identities differ"):
                    analyze_delay.main()

    def test_legacy_role_completeness_before_extraction(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp)
            pair=dict(added_rtt_ms=100, pair=0, phase_ns=0, modes=["off","on"])
            (root/"design.json").write_text(json.dumps(dict(
                fingerprints={}, pairs=[pair], controller_rtt_ms=[100], pairs_per_delay=1)))
            for mode in pair["modes"]:
                attempt=root/"raw"/"rtt-0100"/"pair-00"/mode/"attempt-01"
                attempt.mkdir(parents=True)
                (attempt/"complete.json").write_text("{}")
            both={CONTROL_IMAGE:"sha256:"+"1"*64,DEVICE_IMAGE:"sha256:"+"2"*64}
            endpoint="statim-nfd-endpoints:historical-test"
            cases=[({}, {CONTROL_IMAGE:both[CONTROL_IMAGE]}),
                   ({"endpoint_architecture":"NFD/UDP/header-processor","endpoint_software":endpoint},both),
                   ({"official_kite":True},both)]
            for fields, images in cases:
                with self.subTest(fields=fields), patch.object(analyze_delay,"extract") as extract, \
                        patch.object(sys,"argv",["analyze",str(root),str(root/"out")]):
                    for receipt in root.rglob("complete.json"):
                        (receipt.parent/"run-meta.json").write_text(json.dumps(dict(fields,images=images)))
                    with self.assertRaisesRegex(ValueError,"legacy .*image"):
                        analyze_delay.main()
                    extract.assert_not_called()

    def test_collection_and_resume_pin_actual_images(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            design = folder/"campaign"
            ids = image_ids()
            fingerprints = {"harness": {"example.py": "same-source"}}

            def capture(argv, check):
                dest = Path(argv[4])
                self.assertEqual(json.loads(argv[argv.index("--runtime-images")+1]), ids)
                dest.mkdir(parents=True)
                (dest/"raw.zip").write_bytes(b"receipt fixture")
                settings = dict(control_rtt_ms=int(argv[argv.index("--control-rtt-ms")+1]),
                                sweep_pair=0, sweep_mode=argv[argv.index("--sweep-mode")+1], cpus=None)
                (dest/"run-meta.json").write_text(json.dumps(dict(fingerprints, images=ids, args=settings)))
                (dest/"complete.json").write_text(json.dumps(dict(trials=1, archive_sha256=sha(dest/"raw.zip"))))

            with patch.object(campaign, "runtime_images", return_value=ids), \
                    patch.object(campaign, "local_files", side_effect=lambda *a,**kw:dict(fingerprints)), \
                    patch.object(campaign, "docker", return_value="8"), \
                    patch.object(campaign.subprocess, "run", side_effect=capture) as calls, \
                    patch.object(analyze_delay, "extract"), \
                    patch.object(sys, "argv", ["campaign", str(folder/"build"), str(design),
                                              "--pairs-per-delay", "1"]):
                campaign.main()
                self.assertEqual(calls.call_count,14)
                self.assertEqual(json.loads((design/"design.json").read_text())["fingerprints"]["images"],ids)
                campaign.main()
                self.assertEqual(calls.call_count,14)
                record=next(design.rglob("run-meta.json"))
                value=json.loads(record.read_text())
                value["images"]["control"]="sha256:"+"f"*64
                record.write_text(json.dumps(value))
                with self.assertRaisesRegex(ValueError,"acquisition mismatch"):
                    campaign.main()
                self.assertEqual(calls.call_count,14)

    def test_smoke_preserves_incomplete_arm_and_resumes(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp)
            output=root/"smoke"
            failed=output/"off"
            failed.mkdir(parents=True)
            (failed/"driver.log").write_text("startup failed")
            ids=image_ids()
            def capture(argv, check):
                dest=Path(argv[4])
                dest.mkdir(parents=True)
                (dest/"run-meta.json").write_text(json.dumps({"images":ids}))
                (dest/"complete.json").write_text("{}")
            def extract(dest):
                mode="on" if dest.name=="on" else "off"
                return [dict(added_rtt_ms=100, pair=0, enabled=int(mode=="on"), start_id=mode,
                             first_interest_ms=10., first_data_ms=30.)], []
            with patch.object(reproduce, "runtime_images", return_value=ids), \
                    patch.object(reproduce, "local_files", side_effect=lambda *a,**kw:{}), \
                    patch.object(reproduce.subprocess, "run", side_effect=capture) as calls, \
                    patch.object(reproduce, "extract", side_effect=extract):
                reproduce.smoke(root/"build",output)
                reproduce.smoke(root/"build",output)
                self.assertEqual(calls.call_count,2)
                self.assertEqual((failed/"driver.log").read_text(),"startup failed")
                self.assertTrue((failed/"attempt-02"/"complete.json").is_file())
                self.assertEqual(select_attempt(failed,flat_first=True),(failed/"attempt-02",True))

    def test_cpu_affinity_and_image_id_syntax(self):
        self.assertEqual(parse_cpus("0,1,4-5"),parse_cpus("0-1,4,5"))
        self.assertNotEqual(parse_cpus("0-2"),parse_cpus("0,1"))
        with self.assertRaises(ValueError):
            parse_cpus("3-1")
        with self.assertRaises(ValueError):
            check_images({"control": "mutable-tag"})

    def test_export_validation_uses_decompressed_bytes(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp)
            payload=b"locked tar fixture"*1024
            expected=hashlib.sha256(payload).hexdigest()
            with patch.object(prepare,"SWITCH_TAR",expected), \
                    patch.object(prepare,"CONTROLLER_TARS",{expected}):
                (root/"switch.tgz").write_bytes(gzip.compress(payload,compresslevel=1,mtime=0))
                (root/"controller.tgz").write_bytes(gzip.compress(payload,compresslevel=9,mtime=1))
                self.assertNotEqual(sha(root/"switch.tgz"),sha(root/"controller.tgz"))
                prepare.verify_exports(root)
                (root/"controller.tgz").write_bytes(gzip.compress(b"different source"))
                with self.assertRaisesRegex(ValueError,"controller.tgz"):
                    prepare.verify_exports(root)


if __name__=="__main__":
    unittest.main()
