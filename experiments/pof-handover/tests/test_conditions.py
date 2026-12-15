"""Check the workload and attachment evidence independently of forwarding success."""
from copy import deepcopy
import io
import json
from unittest import TestCase
from zipfile import ZipFile

from analysis.conditions import MS, SECOND, check_gates, trace_schedule, traffic_stop, traffic_window


class TrialConditionsTests(TestCase):
    def test_final_gates_on_both_devices(self):
        queues = [dict(dev=dev, root=True, kind="netem",
                       options={"delay": {"delay": .01}, "rate": {"rate": 125000000}, "limit": 10000})
                  for dev in ("hosta", "r3a", "hostb", "r6b")]
        for q in queues[:2]:
            q["options"]["loss-random"] = {"loss": 1}
        check_gates(queues)
        for i, q in enumerate(queues):
            with self.subTest(dev=q["dev"]):
                flipped = deepcopy(queues)
                flipped[i]["options"]["loss-random"] = {"loss": int(i > 1)}
                with self.assertRaisesRegex(ValueError, "attachment gate"):
                    check_gates(flipped)
        with self.assertRaisesRegex(ValueError, "qdisc"):
            check_gates(queues + queues[:1])

    def test_complete_window_and_censoring(self):
        # Even after 10 s of observation, data can legitimately remain absent.
        move = SECOND
        full = dict(enumerate(range(move - MS, move + 10 * SECOND + MS, MS)))
        self.assertEqual(traffic_window(full, move, None, True)["ordinary_window_complete"], 1)
        short = {i: tick for i, tick in full.items() if tick <= move + 9500 * MS}
        for first, strict in ((None, True), (None, False), ((move + 100 * MS,), True),
                              ((move + 11 * SECOND,), False)):
            with self.assertRaisesRegex(ValueError, "9500.000 ms"):
                traffic_window(short, move, first, strict)
        # The early endpoint in a historical trial is still directly observed.
        self.assertEqual(traffic_window(short, move, (move + 100 * MS,), False)["ordinary_window_complete"], 0)
        with self.assertRaisesRegex(ValueError, "0 issues in the final second"):
            traffic_window({0: move - MS, 1: move + 10 * SECOND}, move, None, True)

    def test_internal_workload_pause_is_reported_even_on_endpoint_recovery(self):
        move = SECOND
        issued = dict(enumerate(move + t * MS for t in (-40, 100, 9500, 10100)))
        row = traffic_window(issued, move, (move+9600*MS,), True)
        self.assertEqual(row["workload_quality"], "one_second_gap")
        self.assertEqual(row["ordinary_window_complete"], 0)
        self.assertEqual(row["ordinary_max_gap_ms"], 9400)
        self.assertEqual(row["ordinary_max_gap_before_first_ms"], 9400)
        self.assertEqual(json.loads(row["ordinary_issued_by_second"]), [1]+[0]*8+[1])

    def test_signed_trace_rounds_and_actual_signals(self):
        move, refresh = SECOND, 2 * SECOND
        events = [dict(event="reattach", when=move, scheduled=move - 2 * MS,
                       detach_started=move - MS, detached=move, trigger=20)]
        rows = []
        for i in range(5):
            target = move + 10 * MS + i * refresh
            name = "/rv/32=KITE/alice/photo/signed-%d" % i
            events.append(dict(event="trace_signal", trigger=20 + i, ns=target + MS, target_ns=target))
            events.append(dict(event="trace_sent", trigger=20 + i, ns=target + 2 * MS,
                               face="b", name=name, timestamp_ms=100 + i))
            rows.append("%d\tT\t2\trequest\t%d\t5000\t/rv/alice/photo\t%s" %
                        (target + 2 * MS, 100 + i, name))

        def check(obs, lines=rows, period=refresh, strict=True):
            with ZipFile(io.BytesIO(), "w") as z:
                z.writestr("producer-kite.tsv", "\n".join(lines))
                return trace_schedule(z, obs, move, period, strict)

        self.assertEqual(check(events)["trace_local_requests"], 5)
        self.assertEqual(check([e for e in events if e["event"] != "trace_signal"], strict=False)
                         ["trace_schedule_evidence"], "wire")
        with self.assertRaisesRegex(ValueError, "physical interface"):
            check(events, rows[:-1])
        with self.assertRaisesRegex(ValueError, "signals"):
            check(events[:1] + events[2:])
        shifted = deepcopy(events)
        shifted[1]["ns"] += 3 * MS
        with self.assertRaisesRegex(ValueError, "local KITE signal"):
            check(shifted)
        shifted[1] = dict(events[1], target_ns=move + 11 * MS)
        with self.assertRaisesRegex(ValueError, "scheduled time"):
            check(shifted)
        late = deepcopy(events)
        original = late[2]["ns"]
        late[2]["ns"] += refresh
        late_wire = list(rows)
        late_wire[0] = late_wire[0].replace(str(original), str(late[2]["ns"]), 1)
        with self.assertRaisesRegex(ValueError, "outside its scheduled refresh round"):
            check(late, late_wire)
        with self.assertRaisesRegex(ValueError, "post-attachment KITE Requests"):
            check(events, period=6500 * MS)

    def test_same_client_finishes_relative_to_actual_reattachment(self):
        attach = dict(scheduled=SECOND, when=SECOND + 600 * MS)
        target = attach["when"] + 10100 * MS
        tr = dict(trial=1, phase_ns=0)
        start = attach["scheduled"] - 150 * MS
        stamps = range(start + MS, target + 2 * MS, MS)
        ordinary = {s: t for s, t in enumerate(stamps, 1001000)}
        rec = [dict(event="train", start=start, stop=None, first=1001000, period=MS, trial=1),
               dict(event="train_stop", ns=target, target_ns=target, trial=1),
               dict(event="train_done", sent=len(stamps), received=1, ns=stamps[-1] + SECOND, trial=1)]
        def check(records=rec, requests=ordinary, count=len(stamps)):
            with ZipFile(io.BytesIO(), "w") as z:
                z.writestr("consumer.jsonl", "\n".join(map(json.dumps, records)))
                z.writestr("consumer-app.tsv", "%d\tD\t/rv/alice/photo/data/1001000\n" % target)
                z.writestr("consumer-traffic.log", "== Interest Traffic Report ==\n"
                           "Total Interests Sent = %d\nTotal Responses Received = 1\n" % count)
                return traffic_stop(z, tr, attach, requests, True)
        self.assertEqual(check()["ordinary_stop_to_final_issue_ms"], 1)
        with self.assertRaisesRegex(ValueError, "stop target"):
            check([rec[0], dict(rec[1], target_ns=target-600*MS), rec[2]])
        with self.assertRaisesRegex(ValueError, "upstream traffic report"):
            check(count=len(stamps)-1)
        bad = dict(ordinary)
        bad[0] = bad.pop(1001000)
        with self.assertRaisesRegex(ValueError, "Interest sequence"):
            check(requests=bad)
        with self.assertRaisesRegex(ValueError, "actual stop signal"):
            check([rec[0], dict(rec[1], ns=target+2*MS), rec[2]])
