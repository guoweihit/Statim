"""Run the full control-delay sweep or verify one pair with the same cold-start protocol."""
import argparse
import json
from pathlib import Path
import subprocess
import sys

from analysis.analyze_delay import extract
from analysis.audit import csvout
from run import ROOT, local_files, runtime_images, select_attempt


def smoke(build, output):
    inputs, runtime = build / "pof-inputs", build / "runtime"
    fingerprints = local_files(inputs, runtime, control_delay=True)
    fingerprints["images"] = runtime_images()
    trials, updates = [], []
    for mode in ("off", "on"):
        dest, completed = select_attempt(output / mode, flat_first=True)
        if not completed:
            subprocess.run([sys.executable, "-B", str(ROOT / "run.py"), str(inputs), str(dest),
                            "--runtime", str(runtime), "--control-rtt-ms", "100",
                            "--sweep-pair", "0", "--sweep-mode", mode,
                            "--runtime-images", json.dumps(fingerprints["images"])], check=True)
        meta = json.loads((dest / "run-meta.json").read_text())
        if any(meta[k] != v for k, v in fingerprints.items()):
            raise ValueError("Existing run differs from this build: " + str(dest))
        rows, events = extract(dest)
        if len(rows) != 1 or (rows[0]["added_rtt_ms"], rows[0]["pair"], rows[0]["enabled"]) != (100, 0, int(mode == "on")):
            raise ValueError("Unexpected smoke configuration in " + str(dest))
        trials.extend(rows)
        updates.extend(events)
    if trials[0]["start_id"] == trials[1]["start_id"]:
        raise ValueError("Expected two independently started testbeds")
    if any(row["first_interest_ms"] == "" or row["first_data_ms"] == "" for row in trials):
        raise RuntimeError("Smoke check did not observe a complete endpoint exchange in both modes")
    csvout(output / "trials.csv", trials)
    csvout(output / "control-updates.csv", updates)
    print("Verified two independent handovers at 100 ms added RTT.")


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("kind", choices=("smoke", "paper"))
    p.add_argument("build", type=Path, help="directory populated by prepare.py")
    p.add_argument("output", type=Path, help="directory dedicated to this experiment and build")
    a = p.parse_args()
    if not __debug__:
        p.error("run with Python assertions enabled for the audits")
    build, output = a.build.resolve(), a.output.resolve()
    if a.kind == "smoke":
        smoke(build, output)
        return
    analysis = output / "analysis"
    for module, args in (("control_delay_campaign", (build, output)),
                         ("analysis.analyze_delay", (output, analysis)),
                         ("analysis.summarize_delay", (analysis,))):
        subprocess.run([sys.executable, "-B", "-m", module, *map(str, args)], cwd=ROOT, check=True)


if __name__ == "__main__":
    main()
