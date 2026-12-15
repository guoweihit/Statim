"""Schedule ordinary NFD applications and the mobile attachment. Data packets never pass through this driver."""
import json
from collections import deque
import math
import os
import re
from pathlib import Path
import selectors
import signal
import socket
import subprocess
from time import monotonic, monotonic_ns, sleep
import traceback

from setup_net import gate
from endpoint_records import sequence

UNIT = 1_000_000
REFRESH = 2_000_000_000
DISPATCH = 10_000_000


def bridge_command(command):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.settimeout(2)
        sock.connect(("127.0.0.1", 16364))
        sock.send(command.encode("ascii"))
        if sock.recv(32) != b"ok":
            raise RuntimeError("header processor did not acknowledge " + command)


class Endpoint:
    def __init__(self, role, pipe, out):
        self.role, self.pipe, self.out = role, pipe, out
        self.events = (out / (role + ".jsonl")).open("w", buffering=1)
        self.selector = selectors.DefaultSelector()
        self.selector.register(pipe, selectors.EVENT_READ, "command")
        self.trial = 0
        self.move_at = self.trace_at = self.stream_at = self.stream_stop_at = None
        self.client = self.kite = self.server = None
        self.pending_triggers = deque()
        self.sent_requests = {}
        self.origin = None
        self.kite_events = None
        if role in ("rv", "producer"):
            self.kite_events = (out/(role+"-kite.tsv")).open()
            args = (["kiterv", "/rv"] if role=="rv" else
                    ["kiteproducer", "-r", "/rv", "-p", "/alice/photo", "-l", "5000"])
            with (out/(role+"-kite-app.log")).open("w") as log:
                self.kite = subprocess.Popen(args,stdout=log,stderr=subprocess.STDOUT,
                                            env=dict(os.environ,NDN_LOG="kite.*=DEBUG"))
            self.wait_route("/rv" if role=="rv" else "/rv/alice/photo", self.kite)
        if role == "producer":
            config = Path("/tmp/producer.conf")
            config.write_text("Name=/rv/alice/photo/data\nContent=" + "x"*1024 +
                              "\nSigningInfo=id:/localhost/identity/digest-sha256\n")
            self.server = self.traffic(["ndn-traffic-server","-q",str(config)],"producer")
            self.wait_route("/rv/alice/photo/data", self.server)

    @staticmethod
    def wait_route(prefix, process):
        end = monotonic()+8
        while monotonic()<end:
            if process.poll() is not None:
                raise RuntimeError("application exited while registering "+prefix)
            routes = subprocess.run(["nfdc","route","list"],capture_output=True,text=True,check=True).stdout
            if any(("prefix="+prefix+" ") in line and "origin=app" in line for line in routes.splitlines()):
                return
            sleep(.05)
        raise RuntimeError("NFD did not register "+prefix)

    def traffic(self, args, who):
        env = dict(os.environ, STATIM_APP_LOG=str(self.out / (who + "-app.tsv")))
        with (self.out / (who + "-traffic.log")).open("a") as log:
            return subprocess.Popen(args, env=env, stdout=log, stderr=subprocess.STDOUT)

    def note(self, event, send=False, observed_ns=None, **values):
        row = dict(values, trial=self.trial, ns=monotonic_ns() if observed_ns is None else observed_ns, event=event)
        self.events.write(json.dumps(row, separators=(",", ":")) + "\n")
        if send:
            self.pipe.send((event, row))

    def trace(self, trigger, target=None):
        self.pending_triggers.append(trigger)
        dispatched = monotonic_ns()
        self.kite.send_signal(signal.SIGINT)
        if target is not None:
            self.note("trace_signal", observed_ns=dispatched, trigger=trigger, target_ns=target)

    def observe_kite(self):
        if self.kite is None or self.origin is None:
            return
        if self.kite.poll() is not None:
            raise RuntimeError("official KITE daemon stopped")
        for line in self.kite_events:
            tick,direction,face,kind,timestamp,lease,prefix,name = line.rstrip("\n").split("\t")
            stamp=int(timestamp)
            g=stamp-self.origin
            if prefix!="/rv/alice/photo" or int(lease)!=5000 or not 0<g<2**32:
                raise ValueError("KITE prefix, expiration or timestamp mismatch")
            fields=dict(g=g,timestamp_ms=stamp,lease_ms=int(lease),name=name)
            if self.role=="producer" and direction=="T" and kind=="request":
                trigger=self.pending_triggers.popleft()
                self.sent_requests[name]=trigger
                self.note("trace_sent",True,int(tick),trigger=trigger,face={"1":"a","2":"b"}[face],**fields)
            elif self.role=="producer" and direction=="R" and kind=="ack":
                self.note("trace_return",True,int(tick),trigger=self.sent_requests[name],face={"1":"a","2":"b"}[face],**fields)
            elif self.role=="rv" and direction=="T" and kind=="ack":
                self.note("td",observed_ns=int(tick),**fields)

    def start_client(self, seq, count, period, single):
        if self.client is not None:
            raise RuntimeError("overlapping traffic trains")
        interval, rem = divmod(period, 1_000_000)
        if rem or interval < 1:
            raise ValueError("the upstream client uses positive integer millisecond intervals")
        config = Path("/tmp/consumer.conf")
        config.write_text("TrafficPercentage=100\nName=/rv/alice/photo/data\n"
                          "NameAppendSequenceNumber={}\nInterestLifetime=2000\n".format(seq))
        log = self.out / "consumer-traffic.log"
        self.client_log_offset = log.stat().st_size if log.exists() else 0
        self.expected_count = count
        count_args = [] if count is None else ["-c", str(count)]
        self.client = self.traffic(["ndn-traffic-client", "-q", "-i", str(interval), *count_args,
                                    str(config)], "consumer")
        self.single = seq if single else None

    def command(self, cmd, *vals):
        if cmd == "config":
            self.trial = vals[0]
            self.origin = vals[4]
            self.note("configured", True)
        elif cmd == "flush":
            bridge_command("flush")
            self.note("flushed", True)
        elif cmd == "old":
            gate("b", False)
            bridge_command("a")
            gate("a", True)
            self.move_at = self.trace_at = None
            self.trace(vals[0])
        elif cmd == "move":
            self.generation, self.move_at, self.refresh_duration = vals
        elif cmd == "single":
            self.start_client(vals[0], 1, 1_000_000, True)
        elif cmd == "stream":
            self.stream_at, stop, period, seq = vals
            count = None if stop is None else math.ceil((stop-self.stream_at)/period)
            self.stream = (seq, count, period, False)
            self.note("train", start=self.stream_at, stop=stop, period=period, first=seq)
        elif cmd == "finish_stream":
            self.stream_stop_at, = vals
        else:
            raise ValueError(cmd)

    def tick(self):
        self.observe_kite()
        now = monotonic_ns()
        if self.move_at is not None and now >= self.move_at:
            scheduled, self.move_at = self.move_at, None
            begin = monotonic_ns()
            gate("a", False)
            detached = monotonic_ns()
            bridge_command("b")
            gate("b", True)
            attached = monotonic_ns()
            self.note("reattach", True, when=attached, trigger=self.generation, scheduled=scheduled,
                      detach_started=begin, detached=detached)
            self.refresh_end = attached + self.refresh_duration
            self.trace_at = attached + DISPATCH
        if self.trace_at is not None and now >= self.trace_at:
            self.trace(self.generation, self.trace_at)
            self.generation += 1
            self.trace_at += REFRESH
            if self.trace_at >= self.refresh_end:
                self.trace_at = None
        if self.stream_at is not None and now >= self.stream_at:
            self.stream_at = None
            self.start_client(*self.stream)
        if self.stream_stop_at is not None and now >= self.stream_stop_at:
            if self.client is None or self.client.poll() is not None or self.expected_count is not None:
                raise RuntimeError("no continuous traffic train to finish")
            target, self.stream_stop_at = self.stream_stop_at, None
            tick = monotonic_ns()
            self.client.send_signal(signal.SIGUSR1)
            self.note("train_stop", observed_ns=tick, target_ns=target)
        if self.client is not None and self.client.poll() is not None:
            # This upstream release reports ordinary Interest loss with exit status 1.
            with (self.out/"consumer-traffic.log").open("rb") as stream:
                stream.seek(self.client_log_offset)
                report = stream.read().decode()
            sent = re.search(r"Total Interests Sent\s*= (\d+)", report)
            received = re.search(r"Total Responses Received\s*= (\d+)", report)
            sent = int(sent.group(1)) if sent else 0
            received = int(received.group(1)) if received else -1
            expected_loss_status = self.client.returncode == 1 and 0 <= received < sent
            if (self.client.returncode != 0 and not expected_loss_status or "ERROR:" in report or
                    not 0 <= received <= sent or not sent or
                    self.expected_count is not None and sent != self.expected_count):
                raise RuntimeError("incomplete NDN Traffic Generator report: " + report[-500:])
            self.client = None
            if self.single is not None:
                events = (self.out / "consumer-app.tsv").read_text().splitlines()
                if not any(kind=="D" and sequence(uri)==self.single for _,kind,uri in
                           (line.split("\t") for line in events)):
                    raise RuntimeError("no matching application Data for the readiness Interest")
                self.note("check_data", True, seq=self.single)
            else:
                self.note("train_done", True, sent=sent, received=received)
        if self.server and self.server.poll() is not None:
            raise RuntimeError("NDN Traffic Generator server stopped")

    def run(self):
        self.note("started", True)
        try:
            while True:
                self.tick()
                deadlines = [v for v in (self.move_at, self.trace_at, self.stream_at, self.stream_stop_at)
                             if v is not None]
                timeout = min([.02] + [max(0,(v-monotonic_ns())/1e9) for v in deadlines])
                for key, _ in self.selector.select(timeout):
                    cmd, *values = self.pipe.recv()
                    if cmd == "stop":
                        return
                    self.command(cmd, *values)
        finally:
            for proc in (self.client, self.server, self.kite):
                if proc and proc.poll() is None:
                    proc.terminate()
                    proc.wait(timeout=5)
            if self.kite_events is not None:
                self.kite_events.close()
            self.events.close()
            self.selector.close()


def worker(role, pipe, out):
    try:
        Endpoint(role, pipe, out).run()
    except BaseException:
        pipe.send(("failure", {"role": role, "problem": traceback.format_exc()}))
        raise
