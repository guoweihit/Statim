"""Independent identities for native build inputs and the six control sessions."""
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import patch

from analysis.pof_wire import PDU, identify_sessions
import run


class InventoryTests(unittest.TestCase):
    def test_features_identify_a_quiet_switch(self):
        ips = {i: "10.0.0.%d" % i for i in range(1,7)}
        def message(kind, node, endpoint):
            raw = bytearray(216 if kind == 6 else 32)
            struct.pack_into("!I", raw, 8 if kind == 6 else 24, node)
            return PDU(True, kind, bytes(raw), endpoint)
        sessions = {(ip, 6633): [message(6,i,(ip,6633))] for i,ip in ips.items()}
        self.assertEqual(set(identify_sessions(sessions,ips)), set(ips))
        endpoint = (ips[4],6633)
        sessions[endpoint].append(message(10,3,endpoint))
        with self.assertRaisesRegex(ValueError, "Packet-In"):
            identify_sessions(sessions,ips)
        sessions[endpoint] = [message(10,4,endpoint)]
        with self.assertRaisesRegex(ValueError, "Features"):
            identify_sessions(sessions,ips)

    def test_truncated_native_manifests(self):
        with tempfile.TemporaryDirectory() as folder:
            runtime = Path(folder)
            (runtime/"lib").mkdir()
            lib = "libndn-cxx.so.0.6.6"
            programs = ("statim-pof-module", "header-processor")
            deps = "".join("/out/%s:\n\t%s => /opt/kite/lib/%s (0xf)\n" % (p,lib,lib) for p in programs)
            (runtime/"builder-ldd.txt").write_text(deps)
            for name in (*programs, "lib/"+lib, "pofswitch", "pctrl.tar"):
                (runtime/name).write_bytes(name.encode())
            names = ["experiments/pof-handover/"+n for n in ("module.cpp","header-processor.cpp","kite-wire.hpp","pof-frame.hpp","build-module.sh")]
            src = [(n,run.NATIVE/Path(n).name) for n in names]
            src.extend((p.relative_to(run.PUBLIC).as_posix(),p) for p in (run.PUBLIC/"src/ndnSIM/statim/state").glob("*.[ch]pp"))
            data = [(n,runtime/n) for n in (*programs,"lib/"+lib)]
            def manifest(name, entries):
                (runtime/name).write_text("".join(run.sha(path)+"  "+n+"\n" for n,path in entries))
            with patch.object(run, "switch_recipe", return_value={}):
                manifest("source-sha256.txt",src)
                manifest("runtime-sha256.txt",data)
                self.assertEqual(len(run.local_files(runtime,runtime)["cpp_runtime"]),3)
                for name,entries in (("source-sha256.txt",src),("runtime-sha256.txt",data)):
                    for bad in ([],entries[:-1],entries+[entries[0]]):
                        manifest(name,bad)
                        with self.assertRaisesRegex(ValueError,"manifest"):
                            run.local_files(runtime,runtime)
                    manifest(name,entries)
