"""Apply documented, checked changes to the recipient's temporary checkout only."""
import hashlib
from pathlib import Path
import sys


def replace_once(text, old, new):
    if text.count(old) != 1:
        raise ValueError('Expected one occurrence of ' + old)
    return text.replace(old, new, 1)


root = Path(sys.argv[1])
protocol = root / 'pox/openflow/libpof_02.py'
text = protocol.read_text()
digest = lambda source: hashlib.sha256(source.encode('utf-8')).hexdigest()
if digest(text) != 'ad7db1e8bdf9248412a7745e8d4d17b15c59c96d9f3f41d4793cb1d9da28a531':
    raise ValueError('SET_CONFIG source does not match pinned upstream')
start = text.index('class ofp_set_config (')
end = text.index('class ofp_packet_in (', start)
body = text[start:end]
body = replace_once(body, '_MIN_LENGTH = 12', '_MIN_LENGTH = 16')
body = replace_once(body, 'return 12', 'return 16')
if body.count('"!HH"') != 2:
    raise ValueError('Expected the SET_CONFIG packing and unpacking formats')
body = body.replace('"!HH"', '"!LHH"')
body = replace_once(body, '"!LHH", self.flags', '"!LHH", 0, self.flags')
body = replace_once(body, 'offset, (self.flags', 'offset, (_device_id, self.flags')
patched = text[:start] + body + text[end:]
if digest(patched) != '0a68d3a09304bf5fbe8034488bfa6569d2079dd9d47ee970e10c5f7e9256323b':
    raise ValueError('SET_CONFIG change differs from the measured protocol patch')
protocol.write_text('# Locally modified for the Statim reproducer: add the 4-byte device ID in SET_CONFIG.\n' + patched)

# The pinned boot sequence launches pof_01. It also imports the unused legacy of_01,
# which in turn imports libopenflow_01.py. Both legacy modules are omitted here.
boot = root / 'pox/boot.py'
boot.write_text(replace_once(boot.read_text(), '\nimport pox.openflow.of_01\n',
                '\n# Locally modified for the Statim headless reproducer: legacy OpenFlow startup import omitted.\n'))

# Expose the standard 64-bit cookie and cookie_mask to our controller's
# FlowMods before PCTRL packs and sends its database record.
manager = root/'pox/openflow/pofmanager.py'
text = manager.read_text()
for method in ("add_flow_entry", "modify_flow_entry"):
    start = text.index("    def "+method+"(")
    end = text.index("\n    def ",start+1)
    method_text = text[start:end]
    method_text = replace_once(method_text,"counter_enable = True):","counter_enable = True, lease=None):")
    before = "        self.write_of(switch_id, flow_entry)"
    method_text = replace_once(method_text,before,
        "        if lease is not None:\n            flow_entry.cookie, flow_entry.cookie_mask = lease\n"+before)
    text = text[:start]+method_text+text[end:]
manager.write_text(text)
