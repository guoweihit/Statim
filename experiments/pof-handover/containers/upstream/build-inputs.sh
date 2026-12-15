#!/bin/sh
# Run in the pinned Ubuntu 18.04 build image. Inputs are the two public archives.
set -eu
test ! -e /out/pofswitch
mkdir -p /tmp/pof-e2e-source
tar xzf /upstream/switch.tgz -C /tmp/pof-e2e-source --strip-components=1
cd /tmp/pof-e2e-source
python3 - <<'PY'
from pathlib import Path
for f in Path('.').rglob('*'):
    if f.is_file():
        s=f.read_bytes()
        if b'\0' not in s and b'\r\n' in s:
            f.write_bytes(s.replace(b'\r\n',b'\n'))
PY
sh configure > /out/build.log 2>&1
# Link the local lease guard only into the experimental switch. Its sources,
# table matching, FlowMod parsing and packet actions come from the pinned tar.
make -j4 >> /out/build.log 2>&1
cp /recipes/statim-lease.c statim-lease.c
make statim-lease.o CPPFLAGS="-Iinclude" >> /out/build.log 2>&1
rm pofswitch
wrap=""
for symbol in pof_parse_msg_from_controller pofdp_instruction_execute poflr_entry_lookup \
              poflr_add_flow_entry poflr_modify_flow_entry poflr_delete_flow_entry; do
    wrap="$wrap -Wl,--wrap=$symbol"
done
make pofswitch pofswitch_LDADD="statim-lease.o $wrap" >> /out/build.log 2>&1
(cd /recipes && sha256sum statim-lease.c build-inputs.sh) > /out/switch-recipe.sha256
cp pofswitch /out/pofswitch
gzip -dc /upstream/controller.tgz > /out/pctrl.tar
sha256sum /upstream/switch.tgz /upstream/controller.tgz /out/pofswitch /out/pctrl.tar > /out/input-sha256.txt
./pofswitch -v >> /out/input-sha256.txt
