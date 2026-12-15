"""Separate observed forwarding behaviour from the quality of an experiment archive."""
import json
from zipfile import BadZipFile, ZipFile


class Findings:
    def __init__(self):
        self.by_generation = {}

    def add(self, kind, node, generation, **example):
        key = kind, node, generation
        if key not in self.by_generation:
            self.by_generation[key] = dict(kind=kind, node=node, generation=generation,
                                           count=0, first_example=example)
        self.by_generation[key]["count"] += 1

    def fields(self, coverage):
        findings = [self.by_generation[key] for key in sorted(self.by_generation)]
        return dict(protocol_status="observed_violation" if findings else (
                        "no_violation_observed" if coverage else "limited_evidence"),
                    protocol_findings=json.dumps(findings, sort_keys=True))


def finding(report, kind, node, generation, **evidence):
    # Individual strict checks are also used without a measurement collector.
    if report is None:
        raise ValueError("%s at R%s generation %d" % (kind, node, generation))
    report.add(kind, node, generation, **evidence)


def incomplete_attempt(path):
    """A moved trial with ambiguous evidence cannot be automatically replaced."""
    raw = path / "raw.zip"
    if not raw.is_file():
        return dict(disposition="technical_failure", reason="no raw archive", reattachment_recorded=None)
    try:
        with ZipFile(raw) as z:
            if "producer.jsonl" not in z.namelist():
                return dict(disposition="technical_failure", reason="producer log missing", reattachment_recorded=None)
            moves = [e for e in map(json.loads, z.read("producer.jsonl").splitlines()) if e["event"] == "reattach"]
            if not moves:
                return dict(disposition="technical_failure", reason="no recorded reattachment", reattachment_recorded=False)
            result = dict(disposition="unresolved", reason="reattached trial without a verified receipt",
                          reattachment_recorded=True)
            if "producer-edge.tsv" in z.namelist() and len(moves) == 1:
                # Rebuild endpoints independently of the protocol checks, including any
                # missing endpoints. A missing value here is not proof of 10 s censoring.
                from testbed.endpoint_records import business_records
                try:
                    records, checks = business_records(z.read, "/rv/alice/photo/data/",
                                                       "producer-interest-routes.tsv" in z.namelist())
                    move = moves[0]
                    t, t0 = move["trial"], move["when"]
                    times = [r[0] for r in records["producer"] if r[3] == 2 and r[0] >= t0 and
                             r[1] // 1_000_000 == t and 1000 <= r[1] % 1_000_000 < 900000]
                    result["first_interest_ms"] = (min(times) - t0) / 1e6 if times else None
                    seq = checks[str(t)]["first_data_seq"]
                    callbacks = [r[0] for r in records["consumer"] if r[2] == 2 and r[1] == seq]
                    result["first_data_ms"] = (min(callbacks) - t0) / 1e6 if callbacks else None
                except (OSError, BadZipFile, KeyError, ValueError, AssertionError, IndexError) as error:
                    result["endpoint_error"] = str(error)
            return result
    except (BadZipFile, OSError, UnicodeError, ValueError, KeyError) as error:
        return dict(disposition="technical_failure", reason="unreadable archive or producer log: " + str(error),
                    reattachment_recorded=None)


def disposition(path):
    file = path / "disposition.json"
    result = json.loads(file.read_text()) if file.is_file() else incomplete_attempt(path)
    if result["disposition"] not in ("unresolved", "technical_failure"):
        raise ValueError("unexpected attempt disposition: " + str(path))
    exclusion = path / "technical-exclusion.json"
    if exclusion.is_file():
        from run import sha
        decision = json.loads(exclusion.read_text())
        if not decision.get("reason", "").strip() or decision.get("archive_sha256") != sha(path / "raw.zip"):
            raise ValueError("technical exclusion needs a reason and the matching archive digest: " + str(path))
        result.update(disposition="technical_failure", technical_exclusion_reason=decision["reason"])
    return result
