"""Control-update evidence for confirmed and superseded generations."""
from collections import defaultdict
from types import SimpleNamespace
import unittest

from analysis import audit
from analysis.control_chain import first_installation, verify_updates
from analysis.lease import SwitchEvents
from analysis.outcomes import Findings
from testbed import network as net


def pdu(tick):
    return SimpleNamespace(first_us=tick, complete_us=tick)


class ControlChainTests(unittest.TestCase):
    def setUp(self):
        self.local, self.controller, self.messages = (defaultdict(list) for _ in range(3))
        self.local["local", 7] = [dict(ns=10, port=2, deadline=100)]
        self.local["confirmed", 7] = [dict(ns=67, port=2, deadline=100)]
        self.controller[5, 7, "packetin"] = [dict(ns=18, port=2, deadline=100, hold=0)]
        self.controller[5, 7, "write"] = [dict(ns=26, port=2, deadline=100, entry=3, op="modify")]
        self.controller[5, 7, "witness"] = [dict(ns=53, port=2, flag=net.VERIFY, tag=7)]
        self.signature = (net.VERIFY, 2, 7, 100)
        self.messages[net.CONTROL, 7] = [((0, 2, 0, 100), pdu(1000))]
        for stage, time in ((net.PROBE, 1015), (net.WITNESS, 1025), (net.ACK, 1030)):
            self.messages[stage, 7] = [(self.signature, pdu(time))]
        self.modifications = {7: pdu(1010)}
        self.writes = {7: (2, 3, 1)}
        # The controller logs submissions after the call to send returns.
        self.switch = SwitchEvents({}, {7: ("install", 25)}, 0)

    def verify(self):
        verify_updates(5, self.local, self.controller, self.messages,
                       self.modifications, self.writes, self.switch)

    def test_matching_chain_with_retries_and_explicit_acceptance_time(self):
        self.messages[net.WITNESS, 7].insert(0, ((net.VERIFY, 1, 6, 100), pdu(1021)))
        self.messages[net.PROBE, 7].append((self.signature, pdu(1023)))
        self.messages[net.WITNESS, 7].append((self.signature, pdu(1034)))
        self.local["confirmed", 7][0].update(ns=101, accepted_ns=99)
        self.verify()

    def test_incomplete_update_can_be_superseded(self):
        self.local["confirmed", 7].clear()
        self.messages[net.ACK, 7].clear()
        self.controller[5, 7, "witness"].clear()
        self.messages[net.WITNESS, 7].clear()
        self.verify()
        self.switch.outcomes[7] = ("reject", 101)
        self.verify()

    def test_confirmed_generation_requires_its_own_ack(self):
        self.messages[net.ACK, 8] = self.messages.pop((net.ACK, 7))
        with self.assertRaises(ValueError):
            self.verify()

    def test_wrong_probe_cannot_certify_readback(self):
        self.messages[net.PROBE, 7] = [((net.VERIFY, 2, 6, 100), pdu(1017))]
        with self.assertRaisesRegex(ValueError, "matching readback"):
            self.verify()

    def test_only_matching_witness_arrives_after_ack(self):
        self.messages[net.WITNESS, 7] = [((net.VERIFY, 1, 7, 100), pdu(1020)), (self.signature, pdu(1060))]
        with self.assertRaisesRegex(ValueError, "matching readback"):
            self.verify()

    def test_readback_precedes_local_decision(self):
        self.controller[5, 7, "witness"][0]["ns"] = 2
        with self.assertRaisesRegex(ValueError, "readback"):
            self.verify()

    def test_accepted_readback_after_rejected_write(self):
        self.switch.outcomes[7] = ("reject", 101)
        with self.assertRaisesRegex(ValueError, "switch installation"):
            self.verify()

    def test_expired_or_mismatched_local_confirmation(self):
        completion, = self.local["confirmed", 7]
        for changes in (dict(deadline=101), dict(ns=102, accepted_ns=100)):
            with self.subTest(changes=changes):
                self.local["confirmed", 7] = [dict(completion, **changes)]
                with self.assertRaisesRegex(ValueError, "local confirmation"):
                    self.verify()

    def test_first_forward_time_bounds(self):
        decision = (55, audit.TEMP, 7)
        hop = (65, 111, audit.ARRIVAL, 1, 0, audit.TEMP, 7)
        for install, expected in ((50, "at_or_after_install"), (60, "overlaps_install"), (67, "before_install")):
            with self.subTest(install=install):
                self.switch.outcomes[7] = ("install", install)
                self.assertEqual(first_installation(decision, hop, self.switch)["r5_first_forward_vs_install"], expected)
        self.assertEqual(first_installation(decision, hop, None)["r5_first_forward_vs_install"], "unknown")
        self.switch.outcomes.clear()
        self.assertEqual(first_installation(decision, hop, self.switch)["r5_first_forward_vs_install"], "no_install_observed")

    def test_complete_adverse_confirmation_is_an_outcome_but_missing_ack_is_unresolved(self):
        report = Findings()
        self.local["confirmed", 7][0].update(accepted_ns=50)
        verify_updates(5, self.local, self.controller, self.messages, self.modifications, self.writes, self.switch, report)
        self.assertEqual(report.fields(True)["protocol_status"], "observed_violation")
        self.assertIn(("local confirmation before readback",5,7), report.by_generation)
        self.messages[net.ACK, 7].clear()
        with self.assertRaisesRegex(ValueError, "matching ACK"):
            verify_updates(5, self.local, self.controller, self.messages, self.modifications, self.writes, self.switch, report)
