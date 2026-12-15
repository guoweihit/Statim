"""Per-device PCTRL application for one /rv/alice/photo tracing prefix (Python 2.7)."""
import ctypes
import json
import os
from pox.core import core
import pox.openflow.libpof_02 as of
import network as n


class Timespec(ctypes.Structure):
    _fields_=[("sec",ctypes.c_long),("nsec",ctypes.c_long)]


libc=ctypes.CDLL("libc.so.6")
def now():
    t=Timespec()
    if libc.clock_gettime(1,ctypes.byref(t))!=0:
        raise RuntimeError("CLOCK_MONOTONIC")
    return t.sec*1000000000+t.nsec


class Device(object):
    def __init__(self,dpid):
        self.id=dpid
        self.con=None
        self.ports={}
        self.ready=False
        self.route=None
        self.highest=0
        self.pending=None
        self.expiring=0
        self.floor=0
        self.poll=0


class Controller(object):
    def __init__(self):
        self.pm=core.PofManager
        self.devices={}
        self.out=os.environ["GRID_OUT"]
        self.log=open(os.path.join(self.out,"controller.jsonl"),"a",1)
        self.fields={}
        for name,offset,length in [("name_hashes",280,32),("stage_key",96,32),("stage",112,8),("ingress",128,8),
                                   ("output",136,8),("faces_flags",128,24),("installed",184,32)]:
            self.fields[name]=self.pm.get_field(self.pm.new_field(name,offset,length))
        core.openflow.addListeners(self)

    def note(self,event,sw,**values):
        values.update(event=event,node=sw.id,ns=now())
        self.log.write(json.dumps(values,separators=(",",":"))+"\n")

    def sw(self,dpid):
        if dpid not in range(1,7):raise RuntimeError("unknown switch DPID")
        if dpid not in self.devices:self.devices[dpid]=Device(dpid)
        return self.devices[dpid]

    def _handle_ConnectionUp(self,e):
        s=self.sw(e.dpid)
        if s.con is not None and s.con!=e.connection:raise RuntimeError("switch reconnected")
        s.con=e.connection
        self.note("connection",s)
        self.configure(s)

    def _handle_PortStatus(self,e):
        s=self.sw(e.dpid)
        name=e.ofp.desc.name.rstrip("\0")
        if name not in n.ports(s.id):return
        port=e.ofp.desc.port_id
        if name in s.ports:
            if s.ports[name]!=port:raise RuntimeError("port renumbered during session")
            return
        s.ports[name]=port
        self.pm.set_port_of_enable(s.id,port,True)
        self.configure(s)

    def stage(self,kind,key=n.KEY,wild=False,prefix=False):
        return [self.pm.new_matchx(self.fields["stage_key"],"88b5%02x%02x"%(kind,0 if wild else key),
                                   "ffffff00" if wild else "ffffffff"),
                self.pm.new_matchx(self.fields["name_hashes"],n.name_hashes(n.PREFIX).encode("hex") if prefix else "00000000",
                                   "ffffff00" if prefix else "00000000")]
    def set(self,field,value,digits):
        return self.pm.new_action_set_field(self.pm.new_matchx(self.fields[field],("%0*x"%(digits,value)),"f"*digits))
    def output(self,port):
        return self.pm.new_action_output(0,0,0,0,port)
    def act(self,*actions):
        return self.pm.new_ins_apply_actions(list(actions))
    def leg(self,s,port,generation):
        return [self.act(self.set("output",port,2),self.set("installed",generation,8)),s.dispatch]
    def entry(self,s,table,matches,instructions,priority,lease=None):
        index=self.pm.add_flow_entry(s.id,table,matches,instructions,priority,lease=lease)
        if index is None or index<0 or index>65535:raise RuntimeError("add_flow_entry refused")
        return index

    def configure(self,s):
        if s.ready or not s.con or len(s.ports)!=len(n.ports(s.id)):return
        s.ready=True
        s.module=s.ports[n.interface(s.id,"m")]
        s.parent=s.ports[n.interface(s.id,n.PARENT_PEER[s.id])]
        s.first=self.pm.add_flow_table(s.id,"FirstEntryTable",of.OF_MM_TABLE,48,[self.fields["stage_key"],self.fields["name_hashes"]])
        s.egress=self.pm.add_flow_table(s.id,"GridEgress",of.OF_MM_TABLE,48,[self.fields["faces_flags"]])
        s.dispatch=self.pm.new_ins_goto_table(s.id,s.egress,0)
        # Stock pofdp_metadata has len at bytes 0..1, physical input port at byte 2.
        self.entry(s,s.first,self.stage(n.NET),
                   [self.act(self.pm.new_action_set_field_from_metadata(self.fields["ingress"],16),
                             self.output(s.module))],10)
        self.entry(s,s.first,self.stage(n.FORWARD),[s.dispatch],10)
        self.entry(s,s.first,self.stage(n.PARENT),self.leg(s,s.parent,0),10)
        self.entry(s,s.first,self.stage(n.LOOKUP,wild=True),self.leg(s,s.parent,0),1)
        for kind in (n.CONTROL,n.RESET):
            self.entry(s,s.first,self.stage(kind),[self.act(self.pm.new_action_packetin(0))],10)
        # A diagnostic performs the identical authoritative lookup; its output and
        # generation fields are read back *after* that lookup, before physical dispatch.
        for flag in (n.VERIFY,n.RESET_CHECK,n.EXPIRY_CHECK):
            match=self.pm.new_matchx(self.fields["faces_flags"],"0000%02x"%flag,"0000ff")
            self.entry(s,s.egress,[match],
                       [self.act(self.set("stage",n.WITNESS,2),self.pm.new_action_packetin(0))],30)
        for name,port in s.ports.items():
            if port==s.module:continue
            back=self.pm.new_matchx(self.fields["faces_flags"],"%02x%02x00"%(port,port),"ffffff")
            self.entry(s,s.egress,[back],[self.act(self.pm.new_action_drop(0))],20)
            forward=self.pm.new_matchx(self.fields["faces_flags"],"00%02x00"%port,"00ffff")
            self.entry(s,s.egress,[forward],[self.act(self.set("stage",n.NET,2),self.output(port))],10)
        self.note("configured",s,ports=s.ports,parent=s.parent,first=s.first,egress=s.egress)
        path=os.path.join(self.out,"ports-%d.json"%s.id)
        with open(path+".tmp","w") as f:json.dump(s.ports,f)
        os.rename(path+".tmp",path)

    def to_module(self,s,stage,flag,generation,port,tag,deadline):
        msg=of.ofp_packet_out()
        msg.in_port=s.module
        msg.actions.append(of.ofp_action_output(port_id=s.module))
        msg.data="\xff"*6+"\x02\x53\x54\x44\x00\x00"+"\x88\xb5"+n.SHIM.pack(
            stage,n.KEY,0,port,flag,generation,tag,deadline)+n.name_hashes(n.PREFIX)
        s.con.send(msg)

    def remove(self,s,generation,reason):
        if s.route is not None:
            self.pm.delete_flow_entry(s.id,s.first,s.route)
            self.note("delete",s,g=generation,entry=s.route,reason=reason)
            s.route=None

    def probe(self,s,flag,generation,port,tag,deadline):
        if s.pending!=(flag,generation,port,tag,deadline):return
        s.poll+=1
        self.to_module(s,n.PROBE,flag,generation,port,tag,deadline)
        # Retries can overlap in flight at long RTT; pending and poll select the current probe.
        core.callDelayed(1.,self.retry,s,s.pending,s.poll)

    def retry(self,s,pending,serial):
        if s.pending==pending and s.poll==serial:self.probe(s,*pending)

    def expect(self,s,flag,generation,port,tag,deadline):
        s.pending=(flag,generation,port,tag,deadline)
        s.poll=0
        self.probe(s,*s.pending)

    def expire(self,s,generation,deadline):
        if s.highest!=generation or s.expiring!=generation:return
        if now()<deadline:
            core.callDelayed(float(deadline-now())/1e9,self.expire,s,generation,deadline)
            return
        s.expiring=0
        self.remove(s,generation,"deadline")
        self.expect(s,n.EXPIRY_CHECK,generation,s.parent,0,deadline)

    def install(self,s,generation,port,deadline):
        if s.highest!=generation or s.expiring!=generation:return
        if now()>=deadline:
            self.expire(s,generation,deadline)
            return
        actions=self.leg(s,port,generation)
        lease=(deadline,(n.LEASE_COOKIE_MAGIC << 32) | generation)
        if s.route is None:
            op="add";s.route=self.entry(s,s.first,self.stage(n.LOOKUP,prefix=True),actions,20,lease=lease)
        else:
            op="modify"
            if not self.pm.modify_flow_entry(s.id,s.first,s.route,self.stage(n.LOOKUP,prefix=True),actions,20,lease=lease):
                raise RuntimeError("controller rejected modification")
        self.note("write",s,g=generation,port=port,op=op,entry=s.route,deadline=deadline)
        self.expect(s,n.VERIFY,generation,port,generation,deadline)

    def _handle_PacketIn(self,e):
        s=self.sw(e.dpid)
        frame=e.ofp.data[:e.ofp._total_len]
        if len(frame)<14+n.SHIM.size or frame[12:14]!="\x88\xb5":return
        stage,key,ing,port,flag,generation,tag,deadline=n.SHIM.unpack_from(frame,14)
        if key!=n.KEY:return
        if e.ofp.slot_port_id!=s.module:return
        if stage==n.RESET and (generation>s.highest or generation==s.floor==s.highest):
            s.floor=s.highest=generation;s.expiring=0
            self.remove(s,generation,"reset")
            self.expect(s,n.RESET_CHECK,generation,s.parent,0,0)
        elif stage==n.CONTROL and generation>s.highest:
            if (not frame[14+n.WIRE_HEADER_SIZE:].startswith(n.PREFIX_TLV) or port==s.module
                or port not in s.ports.values() or deadline<=now()):return
            s.highest=s.expiring=generation;s.pending=None
            self.note("packetin",s,g=generation,port=port,hold=tag,deadline=deadline)
            if tag:core.callDelayed(tag/1000.,self.install,s,generation,port,deadline)
            else:self.install(s,generation,port,deadline)
            core.callDelayed(max(0.,float(deadline-now())/1e9),self.expire,s,generation,deadline)
        elif stage==n.WITNESS and s.pending is not None:
            expected=s.pending
            if expected!=(flag,generation,port,tag,deadline):
                self.note("witness_miss",s,g=generation,seen=tag,port=port,flag=flag)
                if expected[:2]==(flag,generation):
                    core.callDelayed(.020,self.retry,s,expected,s.poll)
                return
            s.pending=None
            if flag==n.VERIFY and now()>=deadline:
                self.expire(s,generation,deadline)
                return
            reply={n.VERIFY:n.VERIFY,n.RESET_CHECK:n.RESET_REPLY,n.EXPIRY_CHECK:n.EXPIRY_REPLY}[flag]
            self.note("witness",s,g=generation,port=port,tag=tag,flag=flag,polls=s.poll)
            self.to_module(s,n.ACK,reply,generation,port,tag,deadline)

def launch():
    core.registerNew(Controller)
