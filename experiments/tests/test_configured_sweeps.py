# SPDX-License-Identifier: GPL-3.0-or-later
"""Check configurable experiment dimensions and report grouping."""

import csv
import sys
import tempfile
import unittest
from pathlib import Path

EXPERIMENTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(EXPERIMENTS))
sys.path.insert(0, str(EXPERIMENTS / "analysis"))
from configuration import load_config
from matrix import expand
from dataset import write_csv
from module_queue import summarize
from capacity import curves


class ConfiguredTests(unittest.TestCase):
    def config(self, section):
        conf = load_config()
        conf["checks"]["enabled"] = False
        conf["experiments"] = {"a_reader_chosen_name": section}
        return conf

    def test_edited_service_and_grid_generate_real_arguments(self):
        conf = self.config(
            dict(
                systems=["statim"],
                consumer_retransmissions=False,
                module_service_pps=10000,
                module_queue_slots=128,
                module_load_ratios=[1, 1.25],
                seed_first=4,
                seed_last=5,
                controller_delay_s=0.14,
            )
        )
        jobs = expand(conf)
        self.assertEqual(len(jobs), 8)
        self.assertEqual({j["parameters"]["consumer_cbr_frequency"] for j in jobs}, {5000, 6250})
        self.assertEqual({j["parameters"]["seed"] for j in jobs}, {4, 5})
        for j in jobs:
            self.assertIn("--moduleQueueSlots=128", j["argv"])
            self.assertIn("--moduleServicePps=10000", j["argv"])
        conf["experiments"]["different_name"] = conf["experiments"].pop("a_reader_chosen_name")
        self.assertEqual([j["id"] for j in jobs], [j["id"] for j in expand(conf)])
        conf["experiments"]["different_name"]["consumer_cbr_frequency"] = 1000
        with self.assertRaises(ValueError):
            expand(conf)

    def test_numeric_links_and_native_only_path(self):
        settings = dict(
            scenario="path",
            systems=["nfd-kite"],
            trace_path_hops=3,
            consumer_join="middle",
            backbone_delay_ms=[2.5, 8, 4],
            backbone_rate_mbps=80,
            seed_first=7,
            seed_last=7,
            trace_lifetime_s=100,
            refresh_interval_s=100,
            consumer_retransmissions=False,
        )
        conf = self.config(settings)
        jobs = expand(conf)
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]["target"], "kite-path")
        self.assertIn("--backboneDelaysMs=2.5,8,4", jobs[0]["argv"])
        settings["backbone_delay_ms"] = [1.2345644999999996, 8, 4]
        args = expand(self.config(settings))[0]["argv"]
        self.assertIn("--backboneDelaysMs=1.2345644999999996,8,4", args)
        settings["backbone_delay_ms"] = [2, 8]
        with self.assertRaises(ValueError):
            expand(conf)

    def test_backbone_telemetry_and_legacy_display_precision(self):
        from mobility_tables import path_anchor

        config = "[CONFIG] run=1 tracePathHops=2 consumerJoin=middle t_ho=3.5"
        params = dict(seed=1, system="nfd-kite", trace_path_hops=2, consumer_join="middle",
                      backbone_delay_ms=[1.2345649, 0.0000025], backbone_rate_mbps=2.3456789)
        exact = config + "\n[BACKBONE] edge=0 delay_ns=1234565 rate_bps=2345679\n[BACKBONE] edge=1 delay_ns=3 rate_bps=2345679"
        self.assertEqual(path_anchor(exact, params), 3.5)
        with self.assertRaisesRegex(ValueError, "backbone"):
            path_anchor(exact.replace("delay_ns=3 ", "delay_ns=2 "), params)
        with self.assertRaisesRegex(ValueError, "inventory"):
            path_anchor(config, params)
        old = config + "\n[BACKBONE] edge=0 delay_ms=1.23456 rate_mbps=2.34568\n[BACKBONE] edge=1 delay_ms=2.5e-06 rate_mbps=2.34568"
        self.assertEqual(path_anchor(old, params), 3.5)
        with self.assertRaisesRegex(ValueError, "backbone"):
            path_anchor(old.replace("delay_ms=1.23456 ", "delay_ms=1.23457 "), params)

    def test_cbr_period_fits_the_clock_for_direct_and_derived_rates(self):
        base = dict(scenario="handover", systems=["statim"], consumer_retransmissions=False,
                    controller_delay_s=.1, seed_first=1, seed_last=1)
        for setting in (dict(consumer_cbr_frequency=1_000_000_001),
                        dict(module_service_pps=1_000_000_000, module_queue_slots=64, module_load_ratios=[5])):
            with self.subTest(setting=setting), self.assertRaisesRegex(ValueError, "one nanosecond"):
                expand(self.config(dict(base, **setting)))
        cases = expand(self.config(dict(base, consumer_cbr_frequency=1_000_000_000)))
        self.assertTrue(all("--consumerCbrFreq=1000000000" in job["argv"] for job in cases))

    def test_table_counts_missing_arrivals_and_shared_seeds(self):
        from mobility_tables import paths

        common = dict(scenario="path", trace_path_hops=4, consumer_join="middle")
        records = []
        for seed, arm in ((1, "on"), (2, "on"), (1, "off"), (3, "off"), (1, "nfd"), (2, "nfd")):
            params = dict(common, seed=seed, system="nfd-kite" if arm=="nfd" else "statim")
            if arm != "nfd":
                params.update(temporary_forwarding=arm=="on", controller_delay_s=2)
            records.append(dict(job_id=f"{seed}-{arm}", parameters=params, reattach_s=3.,
                                metrics=dict(handover_delay_ms=None if (seed,arm)==(2,"on") else 100.,
                                             window_sent=4000,window_unsatisfied=int((seed,arm)==(2,"on")))))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            paths(records, root, write_csv)
            with (root/"path-conditions.csv").open() as f:
                row, = csv.DictReader(f)
            tex=(root/"tab-path-conditions.tex").read_text()
        self.assertEqual([int(row[k]) for k in ("distinct_seeds","on_observed","on_runs","on_native_latency_pairs",
                                                "off_native_latency_pairs","on_native_unsatisfied_pairs",
                                                "on_native_equal_unsatisfied_pairs")], [3,1,2,1,1,2,1])
        self.assertEqual(row["max_abs_on_minus_native_ms"],"0.0")
        self.assertIn(r"100.000\textsuperscript{1/2}", tex)
        self.assertIn("1/3, 1/3", tex)

    def test_path_pairs_subtract_integers_before_conversion(self):
        from mobility_tables import paths

        common = dict(scenario="path", trace_path_hops=4, consumer_join="middle", seed=1)
        native = dict(job_id="native", parameters=dict(common, system="nfd-kite"), reattach_s=3.0,
                      metrics=dict(handover_delay_ms=100.0, window_unsatisfied=0, window_sent=4))
        enabled = dict(job_id="on", parameters=dict(common, system="statim", temporary_forwarding=True),
                       reattach_s=3.0, handover_delay_ns=100000510,
                       metrics=dict(handover_delay_ms=100.001, window_unsatisfied=0, window_sent=4))
        for exact in (True, False):
            if exact:
                native["handover_delay_ns"] = 100000490
            else:
                native.pop("handover_delay_ns")
            with self.subTest(exact=exact), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp)
                paths([enabled, native], path, write_csv)
                with (path / "path-pairs.csv").open() as f:
                    pair, = csv.DictReader(f)
                with (path / "path-conditions.csv").open() as f:
                    summary, = csv.DictReader(f)
                self.assertEqual(pair["on_minus_native_ns"], "20" if exact else "")
                self.assertEqual(float(pair["on_minus_native_ms"]), 0.000020 if exact else 0.001)
                self.assertEqual(summary["max_abs_on_minus_native_ns"], "20" if exact else "")
                self.assertEqual(int(summary["on_native_ns_pairs"]), int(exact))

    def test_move_gaps_and_diagnostics_follow_seed_selection(self):
        settings = dict(
            systems=["statim"],
            consumer_retransmissions=False,
            temporary_forwarding=True,
            controller_delay_s=0.2,
            second_move_gap_ms=[70, 410],
            router_install_delay_ms=[5, 12, 50, 16, 6, 7],
            router_confirm_delay_ms=80,
            same_face_probe_seeds=[5],
            seed_first=4,
            seed_last=5,
        )
        jobs = expand(self.config(settings))
        self.assertEqual(len(jobs), 6)
        self.assertTrue(all("--routerInstallMs=5,12,50,16,6,7" in j["argv"] for j in jobs))
        probes = [j for j in jobs if j["parameters"].get("trace_same_face")]
        self.assertEqual(
            [(j["parameters"]["second_move_gap_ms"], j["parameters"]["seed"]) for j in probes],
            [(70, 5), (410, 5)],
        )
        settings["router_confirm_delay_ms"] = [5, 10]
        with self.assertRaises(ValueError):
            expand(self.config(settings))

    def test_ingress_snapshot_grid_covers_both_windows(self):
        import ingress
        ms = 1_000_000
        params = dict(system="statim", second_move_gap_ms=20, observation_window_s=.025)
        markers = "B,50000000,6\nC,70000000,2\n"
        err = "[RUN_LOSS] unique_sent=0 never_satisfied_total=0\n" * 4 + "".join(
            f"[OVERLAP_CONTROL] node=R{i} staleAck=0 staleFlow=0\n" for i in range(1,7))
        for ticks, valid in [([40], False), ([40,50,60,70,80], False), ([40,50,60,80,90], False),
                             ([40,50,60,70,80,90], True)]:
            with self.subTest(ticks=ticks):
                rows = markers + "".join(f"F,{tick * ms},2|,1|,,,,\n" for tick in ticks)
                if valid:
                    result = ingress.observe(rows, err, params)
                    self.assertEqual(result["forwarding"]["two_router_cycle_snapshots"], 5)
                else:
                    with self.assertRaisesRegex(ValueError, "snapshot grid"):
                        ingress.observe(rows, err, params)

    def test_ingress_pairs_reject_shifted_disabled_anchors(self):
        import ingress
        observations = dict(t1_ns=100, t2_ns=200, windows={"W2_R4": dict(issued=1, arrived=1, latency_ns=20)})
        params = dict(seed=3, second_move_gap_ms=80)
        native = dict(job_id="native", parameters=dict(params, system="nfd-kite"), ingress=observations)
        off = dict(job_id="off", parameters=dict(params, system="statim", temporary_forwarding=False),
                   ingress=dict(observations, t1_ns=101, t2_ns=201))
        with tempfile.TemporaryDirectory() as tmp, self.assertRaisesRegex(ValueError, "Unmatched handover times"):
            ingress.summarize([native, off], Path(tmp), write_csv)

    def test_ingress_endpoint_totals_include_cross_window_and_unreturned_interests(self):
        import ingress
        p = dict(system="nfd-kite", second_move_gap_ms=80, observation_window_s=2)
        markers = "B,1000000000,6\nC,1080000000,2\n"
        issued = "".join(f"I,1010000000,{s}\n" for s in (0,100000,200000,300000))
        # At R4 the Interest arrives after W1. R6 produces Data but the consumer never gets it.
        received = "P,1090000000,0\nD,1100000000,0\nP,1020000000,200000\n"
        consumers = "".join(f"[RUN_LOSS] node={n} unique_sent=1 never_satisfied_total={miss}\n"
                            for n,miss in ((9,1),(6,0),(10,1),(8,1)))
        producer = "".join(f"[OVERLAP_PRODUCER] ingress={n} responses={count}\n"
                           for n,count in (("R4",1),("R3",0),("R6",1),("R1",0)))
        parts = ingress.observe(markers+issued+received, consumers+producer, p)
        self.assertEqual(parts["windows"]["W1_R4"]["arrived"], 0)
        self.assertEqual(parts["windows"]["W1_R6"]["arrived"], 1)
        self.assertEqual(parts["windows"]["W1_R3"]["issued"], 1)
        self.assertIsNone(parts["windows"]["W1_R3"]["latency_ns"])
        for missing, reason in (("P,1020000000,200000\n", "Producer receipt"),
                                ("D,1100000000,0\n", "consumer totals")):
            with self.assertRaisesRegex(ValueError, reason):
                ingress.observe(markers+issued+received.replace(missing, ""), consumers+producer, p)
        with self.assertRaisesRegex(ValueError, "terminal endpoint"):
            ingress.observe(markers+issued+received, consumers, p)
        # Legacy archives have ordered consumer counters, without a producer-side total.
        legacy = "".join(f"[RUN_LOSS] unique_sent=1 never_satisfied_total={m}\n" for m in (0,1,1,1))
        self.assertEqual(ingress.observe(markers+issued+received, legacy, p)["endpoint_evidence"], "consumer_counts")
        with self.assertRaisesRegex(ValueError, "consumer totals"):
            ingress.observe(markers+issued, legacy, p)

    def test_fault_pass_must_agree_with_both_final_lookups(self):
        from observations import mechanism_cases
        header = ("case,pass,lookup_port,expected_lookup_port,temporary_lookup_port,"
                  "expected_temporary_lookup_port,temporary_fib_size,pending_route_count\n")
        self.assertTrue(mechanism_cases("statim-controller-faults", header+"normal,1,3,3,-1,-1,0,0")[0]["holds"])
        for row in ("normal,1,4,3,-1,-1,0,0", "normal,1,3,3,6,-1,1,0"):
            with self.assertRaisesRegex(ValueError, "final FIB lookups"):
                mechanism_cases("statim-controller-faults", header + row)

    def test_capacity_cdf_draws_solid_samples_and_dashed_model(self):
        from capacity import draw
        windows = {w: curves(50, 10000, 512, w, [530, 540, 550], .01) for w in (.1, .5, 2)}
        with tempfile.TemporaryDirectory() as tmp:
            draw(Path(tmp), windows, .01)
            tex=(Path(tmp)/"fig-tempfib-peaks.tex").read_text()
            empirical=[line for line in tex.splitlines() if line.startswith(r"\addplot+[const plot,")]
            models=[line for line in tex.splitlines() if line.startswith(r"\addplot[black!60,")]
            self.assertEqual((len(empirical), len(models)), (3,3))
            self.assertTrue(all(",solid," in line and "dashed" not in line for line in empirical))
            self.assertTrue(all(",dashed," in line for line in models))

    def test_bound_uses_actual_workload_and_risk(self):
        data, selected = curves(18, 80, 9, 0.23, [10, 14, 17], 0.07)
        k = selected["capacity"]
        self.assertLessEqual(selected["whole_run_risk_bound"], 0.07)
        self.assertGreater(data[k - 9 - 1]["whole_run_risk_bound"], 0.07)
        self.assertEqual(data[0]["capacity"], 9)
        self.assertEqual(selected["above_capacity"], sum(v > k for v in (10, 14, 17)))
        _, all_burst = curves(10, 9, 9, 2, [9], 0.01)
        self.assertEqual((all_burst["capacity"], all_burst["whole_run_risk_bound"]), (9, 0))

    def test_archived_r16_queue_records(self):
        from module_queue import read_queue
        # Relevant fields of the archived 4576 Interests/s, seed 1, disabled run.
        log = """[CONFIG] run=1 r=4576 enableTemporaryFib=0 t_ho=3.6287229434527393
[R16_TI] t_ns=2210000000 seq=2
[R16_TI] t_ns=3638722943 seq=3
[R16_TI] t_ns=5638722943 seq=4
[R16_APP] handover_ns=3628722943 first_new_interest_ns=3939798734
[R16_MODULE] node=4 phase=switch duration_ns=2000000000 arrive2=1 drop2=0
"""
        params = dict(seed=1, consumer_cbr_frequency=4576, temporary_forwarding=False,
                      observation_window_s=2, module_service_pps=9152, module_queue_slots=64)
        auxiliary = {"env": {"LOAD_RATE": "9152", "LOAD_CAP": "64"}}
        self.assertEqual(read_queue(log, params, auxiliary),
                         dict(reattach_ns=3628722943, delay_ns=311075791,
                              first_trace_visits_r5=1, first_trace_drops_r5=0))
        with self.assertRaisesRegex(ValueError, "unique first trace"):
            read_queue(log + "[R16_TI] t_ns=3638722944 seq=9\n", params, auxiliary)

    def test_unpaired_configuration_and_changed_cutoffs(self):
        rec = dict(
            job_id="unpaired",
            parameters=dict(
                seed=4,
                temporary_forwarding=True,
                consumer_cbr_frequency=6500,
                module_service_pps=10000,
                module_queue_slots=128,
                controller_delay_s=0.15,
                observation_window_s=0.4,
            ),
            module_queue=dict(
                reattach_ns=11, delay_ns=320000000, first_trace_visits_r5=1, first_trace_drops_r5=0
            ),
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            summarize([rec], root, write_csv)
            with (root / "overload-pairs.csv").open(encoding="utf8") as f:
                (row,) = csv.DictReader(f)
        self.assertEqual(float(row["actual_load"]), 1.3)
        self.assertEqual(row["on_within_install_delay"], "False")
        self.assertEqual(row["on_within_window"], "True")
        self.assertEqual(row["off_present"], "False")
        self.assertEqual(row["paired_gain_ms"], "")
