"""The configured plan and the archived processes must cover the same experiments."""
from copy import deepcopy
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "analysis"))
from dataset import compare_datasets, verify_plan
from matrix import DEFAULT_CONFIG, counts, expand, load_config


class VerificationTests(unittest.TestCase):
    def test_configuration_is_an_independent_check_on_membership(self):
        config = load_config(DEFAULT_CONFIG)
        for settings in config["experiments"].values():
            settings["enabled"] = False
        jobs = expand(config, "quick", microbenchmark=False)
        self.assertGreater(len(jobs), 1)
        family_counts = counts(jobs)
        plan = dict(schema="statim-experiment-plan-v2", config=config, profile="quick", jobs=jobs,
                    process_count=len(jobs), counts=family_counts, experiment_counts={"functional_checks":len(jobs)},
                    microbenchmark_requested=False)
        identity = {"binaries": {j["target"]: {} for j in jobs}}
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            for job in jobs:
                file = root/"processes"/job["family"]/(job["name"]+".json")
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_text("{}")
            summary = dict(complete=True, process_count=len(jobs), counts=family_counts, expected_counts=family_counts)
            (root/"execution-summary.json").write_text(json.dumps(summary))
            self.assertEqual(verify_plan(root,plan,identity), "reexpanded_configuration_and_process_inventory")
            with self.assertRaisesRegex(ValueError,"Empty"):
                verify_plan(root,dict(plan,jobs=[]),identity)
            with self.assertRaisesRegex(ValueError,"inventory"):
                verify_plan(root,dict(plan,jobs=jobs[:-1]),identity)
            changed = deepcopy(jobs)
            changed[0]["argv"].append("--changed")
            with self.assertRaisesRegex(ValueError,"re-expanded"):
                verify_plan(root,dict(plan,jobs=changed),identity)

    def test_exact_metrics_and_diagnostics_are_compared(self):
        record = dict(target="statim-grid", parameters={"seed":1}, metrics={"handover_delay_ms":100},
                      handover_delay_ns=2000000000, module_queue={"dropped":1},
                      ingress={"windows":{"W2_R1":{"arrived":4}}})
        newer = deepcopy(record)
        newer["handover_delay_ns"] += 1
        newer["module_queue"]["dropped"] = 2
        newer["ingress"]["windows"]["W2_R1"]["arrived"] = 0
        compared = compare_datasets({"records":[newer]}, {"records":[record]})
        self.assertEqual({d["metric"] for d in compared["differences"]},
                         {"handover_delay_ns","module_queue.dropped","ingress.windows.W2_R1.arrived"})
        legacy = dict(record)
        del legacy["handover_delay_ns"]
        limited = compare_datasets({"records":[record]}, {"records":[legacy]})
        self.assertEqual(limited["status"], "matched_shared_metrics_equal")
        self.assertEqual(limited["unavailable_fields"][0]["metric"], "handover_delay_ns")
