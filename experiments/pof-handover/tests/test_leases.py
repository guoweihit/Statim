"""Check expiry at rule execution and at the physical hop using the run's monotonic clock."""
from collections import defaultdict
import json
import struct
import unittest
from types import SimpleNamespace

from analysis import audit
from analysis.control_chain import verify_updates
from analysis.lease import SwitchEvents, flowmod_deadlines, observed_leases, switch_events
from analysis.outcomes import Findings
from testbed import network


def event(time, kind, generation=4, deadline=100, seq=0, flag=0):
    return dict(time_ns=time, event=kind, seq=seq, generation=generation, deadline_ns=deadline, flag=flag)


class LeaseAuditTests(unittest.TestCase):
    def setUp(self):
        self.decisions = {("local",4):[dict(ns=5, deadline=100, port=7)],
                          ("local",5):[dict(ns=75, deadline=220, port=7)]}
        self.limits = {4:100,5:220}

    def test_individual_generation_deadline_and_late_write(self):
        def check(rows):
            return switch_events(rows,self.limits,self.decisions)
        old=event(10,"install")
        new=event(230,"reject",5,220)
        valid=event(99,"lookup",seq=11)
        boundary=event(100,"expired",seq=12)
        result=check([old,valid,boundary,new])
        self.assertEqual(result.selected[11,4],[99])
        self.assertEqual(result.outcomes,{4:("install",10),5:("reject",230)})
        self.assertEqual(result.expired,1)
        for rows in ([old,valid,event(100,"lookup",seq=12),new],
                     [old,valid,event(101,"lookup",deadline=220,seq=12),new],
                     [old,valid,event(230,"install",5,220)],
                     [old,valid],
                     [old,valid,new,event(240,"expired",5,220,12)]):
            with self.subTest(rows=rows),self.assertRaises(ValueError):
                check(rows)

    def test_physical_time_bounds_and_exact_matching(self):
        # The switch can select the old (still valid) rule even though generation 5 was learned at 75.
        def replay(g=4, sent=90, exact=99, strict=True):
            parts={"R5":[(sent,11,audit.I_RX,3,0,audit.AUTH,0)],
                   "R6":[(104,11,audit.ARRIVAL,2,7,audit.AUTH,g)], "producer":[]}
            peers={5:{7:"6"},6:{2:"5"}}
            decisions={5:self.decisions,6:{}}
            clocks={5:SwitchEvents({(11,4):[exact]},{4:("install",10)},0),6:SwitchEvents({}, {}, 0)}
            return observed_leases(parts,peers,{11:1},decisions,False,clocks if strict else None)
        row=replay()
        self.assertEqual(row["lease_authority_hops"],1)
        self.assertEqual(row["lease_switch_business_hits"],1)
        self.assertEqual(row["lease_proven_expired_hops"],0)
        self.assertEqual(row["lease_straddling_hops"],1)
        for args in [dict(exact=101),dict(exact=85),dict(g=5),dict(sent=100)]:
            with self.subTest(args=args),self.assertRaises(ValueError):
                replay(**args)
        self.assertEqual(replay(sent=100,strict=False)["lease_proven_expired_names"],1)

    def test_wire_cookie_and_actual_generation(self):
        b=bytearray(2192);b[32]=2
        b[56:60]=bytes([0x88,0xb5,network.LOOKUP,network.KEY]);b[72:76]=b"\xff"*4
        struct.pack_into("!I",b,444,4)
        struct.pack_into("!QQ",b,16,100,network.LEASE_COOKIE_MAGIC<<32|4)
        f=SimpleNamespace(raw=b,kind=15,incoming=False)
        self.assertEqual(flowmod_deadlines([f],{4:(7,9,0)},2),{4:100})
        struct.pack_into("!I",b,28,5)
        with self.assertRaises(ValueError):
            flowmod_deadlines([f],{4:(7,9,0)},2)

    def test_expired_switch_lookup_with_a_matched_physical_hop_is_an_outcome(self):
        report = Findings()
        events = switch_events([event(10, "install"), event(101, "lookup", seq=11)],
                               {4:100}, self.decisions, node=5, report=report)
        row = observed_leases({"R5":[(95,11,audit.I_RX,3,0,audit.AUTH,0)],
                               "R6":[(104,11,audit.ARRIVAL,2,7,audit.AUTH,4)], "producer":[]},
                              {5:{7:"6"},6:{2:"5"}}, {11:1}, {5:self.decisions, 6:{}}, False,
                              {5:events, 6:SwitchEvents({}, {}, 0)}, report=report)
        self.assertEqual(row["lease_proven_expired_hops"],1)
        self.assertEqual(report.by_generation["expired_physical_hop",5,4]["first_example"]["seq"],11)

    def test_installed_after_acceptance_needs_submission_evidence_to_call_it_in_flight(self):
        local = defaultdict(list, self.decisions)
        packets = defaultdict(list)
        controller = defaultdict(list)
        for g,time,deadline in ((4,10,100),(5,80,220)):
            packets[network.CONTROL,g] = [((0,7,0,deadline),SimpleNamespace(complete_us=time))]
            controller[5,g,"packetin"] = [dict(g=g, ns=time, port=7, deadline=deadline, hold=0)]
        for logged,count in ((79,1),(80,0),(81,0)):
            with self.subTest(submission_logged_ns=logged):
                controller[5,4,"write"] = [dict(ns=logged, op="add", port=7, entry=3, deadline=100)]
                report = Findings()
                state = SwitchEvents({(11,4):[96]}, {4:("install",90)}, 0)
                verify_updates(5,local,controller,packets,{4:SimpleNamespace(complete_us=79)},
                               {4:(7,3,0)},state,report)
                row = observed_leases({"R5":[(94,11,audit.I_RX,1,0,audit.AUTH,0)],
                                       "R6":[(102,11,audit.ARRIVAL,2,7,audit.AUTH,4)], "producer":[]},
                                      {5:{7:"6"},6:{2:"5"}},{11:4},{5:local,6:{}},False,
                                      {5:state,6:SwitchEvents({}, {}, 0)},report=report)
                self.assertEqual(report.fields(True)["protocol_status"], "no_violation_observed")
                self.assertEqual((row["inflight_install_count"],row["inflight_forwarded_hops"]), (count,count))
                column = "inflight_installs" if count else "unknown_submission_order_installs"
                interval, = json.loads(row[column])
                self.assertEqual(interval["first_hop"]["seq"], 11)
                self.assertEqual((interval["submitted_ns"],interval["accepted_ns"],interval["installed_ns"]),
                                 (logged,80,90))
