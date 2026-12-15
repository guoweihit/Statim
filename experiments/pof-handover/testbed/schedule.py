"""Run matched six-router handovers with no orchestration of the route decisions."""
import argparse
from collections import defaultdict
import json
from multiprocessing.connection import Client, wait
from pathlib import Path
import random
import time
import network as n
from actors import UNIT
from module_process import RouterConnection


def trial_plan(block,pairs,conditions):
    rng=random.Random(20261108+block)
    cells=[(h,b,block*pairs+i) for h,b in conditions for i in range(pairs)]
    rng.shuffle(cells)
    out=[]
    for hold,burst,pair in cells:
        arms=[False,True]
        rng.shuffle(arms)
        out.extend(dict(hold_ms=hold,burst=burst,pair=pair,enabled=mode) for mode in arms)
    return out


class Farm:
    def __init__(self,out):
        self.pipes={};self.saved=defaultdict(list)
        try:
            for role in n.ROUTERS + n.HOSTS:
                path = out / (role + ".sock")
                deadline = time.monotonic() + 25
                while True:
                    try:
                        self.pipes[role] = (RouterConnection(path) if role in n.ROUTERS
                                            else Client(str(path), family="AF_UNIX"))
                        break
                    except (FileNotFoundError, ConnectionRefusedError):
                        if time.monotonic() >= deadline:
                            raise
                        time.sleep(.05)
        except BaseException:
            self.stop()
            raise
        self.names={p:r for r,p in self.pipes.items()}

    def send(self,r,*msg):self.pipes[r].send(msg)
    def collect(self,timeout):
        for p in wait(list(self.names),timeout):
            what,record=p.recv()
            if what=="failure":raise RuntimeError(record["problem"])
            self.saved[(self.names[p],what)].append(record)
    def take(self,role,event,match):
        cache=self.saved[(role,event)]
        for i,rec in enumerate(cache):
            if match(rec):return cache.pop(i)
    def expect(self,role,event,match=lambda r:True,timeout=7.):
        end=time.monotonic()+timeout
        while time.monotonic()<end:
            r=self.take(role,event,match)
            if r is not None:return r
            self.collect(min(.15,max(0.,end-time.monotonic())))
        raise RuntimeError("missing {} {} among {}".format(role,event,dict(self.saved)))

    def reset(self,floor):
        remaining=set("R%d"%i for i in range(1,7))
        end=time.monotonic()+6;again=0
        while remaining and time.monotonic()<end:
            if time.monotonic()>=again:
                for r in remaining:self.send(r,"reset")
                again=time.monotonic()+.45
            self.collect(.04)
            remaining={r for r in remaining if self.take(r,"reset_verified",lambda v:v["g"]==floor) is None}
        if remaining:raise RuntimeError("no forwarding-table baseline readback at "+str(sorted(remaining)))

    def check_generation(self,gen,route):
        result={}
        for node,peer in route.items():
            r=self.expect("R%d"%node,"confirmed",lambda v:v["g"]==gen)
            if r["peer"]!=str(peer):raise ValueError(("wrong local decision",node,gen,r,peer))
            result[node]=r["port"]
        return result

    def stop(self):
        for connection in self.pipes.values():
            try:
                connection.send(("stop",))
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                connection.close()


def main():
    cli=argparse.ArgumentParser()
    cli.add_argument("--out",required=True,type=Path)
    cli.add_argument("--block",type=int,default=0)
    cli.add_argument("--pairs",type=int,default=1)
    cli.add_argument("--rate",type=int,default=1000)
    cli.add_argument("--paper-order", action="store_true", help="Use the original baseline pairs and their trial identifiers")
    cli.add_argument("--window-ms",type=int,default=4000)
    cli.add_argument("--control-rtt-ms",type=int)
    cli.add_argument("--sweep-pair",type=int)
    cli.add_argument("--sweep-mode",choices=("off","on"))
    args=cli.parse_args()
    if args.paper_order and args.pairs != 10:
        raise ValueError("the paper baseline uses 10 pairs per block")
    period=1000000000//args.rate
    if args.control_rtt_ms is not None:
        pair=args.sweep_pair
        plans=[dict(pair=pair,trial=pair+1,hold_ms=0,burst=0,enabled=args.sweep_mode=="on",
                    phase_ns=(pair*1255043)%period)]
    else:
        original = [(0,0),(50,0),(0,2)] if args.paper_order else [(0,0)]
        plans=trial_plan(args.block,args.pairs,original)
        for i,r in enumerate(plans,1):r.update(trial=i,phase_ns=(r["pair"]*1255043)%period)
        if args.paper_order:
            plans = [row for row in plans if (row['hold_ms'],row['burst']) == (0,0)]
    plan = dict(rate=args.rate,block=args.block,mbps=0,window_ms=args.window_ms,trials=plans)
    if args.control_rtt_ms is not None:
        plan["control_rtt_ms"] = args.control_rtt_ms
        plan["traffic_after_move_s"] = 10
    origin=time.time_ns()//1_000_000
    for row in plans:
        row["kite_epoch_ms"]=origin
    (args.out/"plan.json").write_text(json.dumps(plan,indent=2))
    deadline=time.monotonic()+(90 if args.control_rtt_ms else 45)
    while any(not (args.out/("ports-%d.json"%i)).exists() for i in range(1,7)):
        if time.monotonic()>deadline:raise RuntimeError("waiting for six PCTRL sessions")
        time.sleep(.05)
    farm=Farm(args.out)
    try:
        for role in farm.pipes:farm.expect(role,"started")
        (args.out / "actors.ready").touch()
        deadline = time.monotonic() + 45
        while not (args.out / "inventory.ready").exists():
            if time.monotonic() >= deadline:
                raise RuntimeError("device inventory did not finish")
            time.sleep(.05)
        if args.control_rtt_ms is not None:
            from delay_trial import measure
            measure(farm, args, plans[0])
            return
        for row in plans:
            trial=row["trial"];base=UNIT*trial;old=100*trial+1;new=old+1
            floor=max(0,time.time_ns()//1_000_000-origin)
            for r in farm.pipes:farm.send(r,"config",trial,row["enabled"],row["hold_ms"],row["burst"],origin,floor)
            for r in farm.pipes:farm.expect(r,"configured",lambda v:v["trial"]==trial)
            farm.reset(floor)
            farm.send("producer","old",old)
            old_wire=farm.expect("producer","trace_return",lambda v:v["trigger"]==old and v["face"]=="a")["g"]
            farm.check_generation(old_wire,n.OLD_NEXT)
            farm.send("consumer","single",base+1)
            farm.expect("consumer","check_data",lambda v:v["seq"]==base+1)
            move_at=time.monotonic_ns()+230000000
            # Leave headroom after the nominal issue window for the real link-gate syscall.
            send_end=move_at+args.window_ms*1000000+100000000
            farm.send("consumer","stream",move_at-150000000+row["phase_ns"],send_end,period,base+1000)
            # Trigger periodic refresh at 2s and 4s. The old-only R3 entry expires at its own deadline.
            farm.send("producer","move",new,move_at,4800000000)
            m=farm.expect("producer","reattach",lambda v:v["trigger"]==new)
            new_wire=farm.expect("producer","trace_return",lambda v:v["trigger"]==new and v["face"]=="b")["g"]
            installed=farm.check_generation(new_wire,n.NEW_NEXT)
            print("trial {} hold {} temp {} new trace {} scheduled lag {:.2f} ms".format(
                trial,row["hold_ms"],int(row["enabled"]),installed,(m["when"]-move_at)*1e-6),flush=True)
            farm.expect("consumer","train_done",lambda v:v["trial"]==trial,timeout=9.)
            for g in (new+1,new+2):
                actual=farm.expect("producer","trace_return",lambda v:v["trigger"]==g and v["face"]=="b")["g"]
                farm.check_generation(actual,n.NEW_NEXT)
            farm.expect("R3","expiry_verified",lambda v:v["g"]==old_wire and v["port"]>0,timeout=8.)
            farm.send("R3","branch_query",base+910000)
            farm.expect("R3","branch_data",lambda v:v["seq"]==base+910000 and v["peer"]=="2")
            farm.send("consumer","single",base+900000)
            farm.expect("consumer","check_data",lambda v:v["seq"]==base+900000)
            # Let the last eligible Interest live out its full 2s before changing another attachment.
            end=m["when"]+args.window_ms*1000000+2000000000
            while True:
                remaining=end-time.monotonic_ns()
                if remaining<=0:break
                farm.collect(min(.15,remaining*1e-9))
            for r in farm.pipes:farm.send(r,"flush")
            for r in farm.pipes:farm.expect(r,"flushed",lambda v:v["trial"]==trial)
    finally:
        farm.stop()


if __name__=="__main__":main()
