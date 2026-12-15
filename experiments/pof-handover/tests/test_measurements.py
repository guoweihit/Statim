"""Regression cases for producer attachment and last-hop provenance."""
import unittest

from analysis import audit
from analysis.analyze_delay import delivery_round, forwarding_source, physical_path
from analysis.summarize_delay import generation_class, r5_source
from testbed.endpoint_records import PREFIX, business_records


def endpoint_fixture(interest_face, data_face, returned, temporary, installed):
    # Include a completed warm-up so an unanswered handover is a valid recording.
    seq = 1001000
    warm = PREFIX + "1000001"
    name = PREFIX + str(seq)
    ingress = 90 if interest_face == 1 else 110
    sources = {
        "producer-edge.tsv": (
            f"3\tR\t1\t5\t{warm}\n5\tT\t1\t6\t{warm}\n"
            f"{ingress}\tR\t{interest_face}\t5\t{name}\n150\tT\t{data_face}\t6\t{name}\n"),
        "producer-app.tsv": f"4\tP\t{warm}\n120\tP\t{name}\n",
        "consumer-edge.tsv": f"7\tR\t1\t6\t{warm}\n" + (f"160\tR\t1\t6\t{name}\n" if returned else ""),
        "consumer-app.tsv": f"1\tI\t{warm}\n8\tD\t{warm}\n80\tI\t{name}\n" + (f"170\tD\t{name}\n" if returned else ""),
        "producer-interest-routes.tsv": (
            "time_ns\tface\ttemporary_generation\tinstalled_generation\tname\n"
            f"3\t1\t0\t29\t{warm}\n{ingress}\t{interest_face}\t{temporary}\t{installed}\t{name}\n"),
        "producer.jsonl": '{"event":"reattach","trial":1,"when":100}\n',
        "rv-edge.tsv": "",
    }
    return sources, seq


class MeasurementTest(unittest.TestCase):
    def test_data_egress_and_last_hop(self):
        for inf, outf, arrived, temp, auth, source in (
                (2,2,True,84,0,audit.TEMP), (1,2,True,0,93,audit.AUTH),
                (1,2,False,0,93,audit.AUTH), (2,1,True,84,0,audit.TEMP)):
            with self.subTest(inf=inf,outf=outf,arrived=arrived):
                files, seq = endpoint_fixture(inf,outf,arrived,temp,auth)
                records, checks = business_records(lambda n:files[n].encode(),PREFIX,True)
                first = next(r for r in records["producer"] if r[1]==seq)
                self.assertEqual((first[3],first[5],first[6]),(inf,source,temp or auth))
                data = [r for r in records["consumer"] if r[1]==seq and r[2]==audit.D_RX]
                self.assertEqual([(r[3], r[4]) for r in data], [(outf,inf)] if arrived else [])
                new = arrived and outf==2
                self.assertEqual(checks["1"]["verified_application_returns"],int(new))
                self.assertEqual(checks["1"]["first_data_seq"],seq if new else None)
                self.assertEqual(checks["1"]["first_data_interest_ingress"],inf if new else None)

    def test_old_observation_and_missing_wire_evidence(self):
        files, seq = endpoint_fixture(1,2,True,0,93)
        files.pop("producer-interest-routes.tsv")
        records, checks = business_records(lambda n:files[n].encode(),PREFIX,False)
        self.assertEqual(checks["1"]["first_data_seq"],seq)
        self.assertEqual(records["producer"][-1][-2:],(0,0))
        self.assertEqual(forwarding_source((1,audit.AUTH,0),None,"",True),"unknown")
        with self.assertRaises(KeyError):
            business_records(lambda n:files[n].encode(),PREFIX,True)

    def test_cross_face_physical_paths(self):
        peers = {4:{1:"c",2:"3",3:"6"},3:{1:"4",2:"a"},6:{1:"4",2:"b"}}
        path = physical_path(5,1,{5:[(1,4,1),(2,3,1)]},{5:[(5,6,2,1),(6,4,3,1)]},
                             peers,True,data_face=2)
        self.assertEqual(path,"4>3")

    def test_recovery_classification(self):
        generations = [65,2065,4064]
        for tags, ordinal, group in (((65,65),1,"initial"),((65,2065),2,"later"),
                                     ((4064,2065),3,"later"),((0,0),"","unknown"),
                                     ((65,""),"","unknown"),((52,65),"","other")):
            with self.subTest(tags=tags):
                observed_round = delivery_round(tags,generations)
                self.assertEqual(observed_round,ordinal)
                row={"first_interest_ms":"5","first_route_round":str(observed_round),
                     "r5_first_delivered_tag":str(tags[0]),"r6_first_delivered_tag":str(tags[1])}
                self.assertEqual(generation_class(row),group)
                row["first_interest_ms"]=""
                self.assertEqual(generation_class(row),"no_arrival")

    def test_r5_lookup_requires_correlated_evidence(self):
        for path, wire, tag, wanted in ((audit.AUTH,audit.AUTH,84,"authority"),
             (audit.TEMP,audit.TEMP,84,"temporary"),(audit.BASE,audit.AUTH,0,"fallback"),
             (audit.AUTH,audit.AUTH,0,"fallback"),(audit.AUTH,None,"","unknown")):
            self.assertEqual(forwarding_source((1,path,tag),wire,tag,True),wanted)
            self.assertEqual(r5_source(dict(first_interest_ms="5",r5_lookup=str(path),
                                            r5_first_delivered_tag=str(tag))),wanted)
        with self.assertRaises(ValueError):
            forwarding_source((1,audit.TEMP,81),audit.AUTH,84,True)


if __name__=="__main__":
    unittest.main()
