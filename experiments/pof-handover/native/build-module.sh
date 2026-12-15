#!/bin/sh
# Run inside the isolated native ndn-cxx builder; /src is a read-only checkout.
set -eu
state=/src/src/ndnSIM/statim
mkdir -p /out/lib
cd /tmp
g++ -std=c++14 -O2 -Wall -Wextra -pedantic -I"$state" \
    /src/experiments/pof-handover/module.cpp "$state/state/pending-interest-table.cpp" \
    "$state/state/temporary-forwarding-table.cpp" "$state/state/pending-routes.cpp" \
    $(pkg-config --cflags --libs libndn-cxx) -o /out/statim-pof-module
g++ -std=c++14 -O2 -Wall -Wextra -pedantic /src/experiments/pof-handover/header-processor.cpp \
    $(pkg-config --cflags --libs libndn-cxx) -o /out/header-processor
export LD_LIBRARY_PATH=/opt/kite/lib
ldd /out/statim-pof-module /out/header-processor > /out/builder-ldd.txt
if grep -q 'not found' /out/builder-ldd.txt; then exit 1; fi
# Keep private, ABI-matched dependencies for the measurement container. The
# public artifact contains sources/recipes only, never this generated directory.
awk '$2 == "=>" && $3 ~ /^\// {print $1, $3}' /out/builder-ldd.txt |
while read -r soname path; do
    case "$soname" in
        libc.so.*|libpthread.so.*|libdl.so.*|libm.so.*|librt.so.*|libresolv.so.*|libgcc_s.so.*|libstdc++.so.*) continue ;;
    esac
    cp -L "$path" "/out/lib/$soname"
done
cd /out
sha256sum statim-pof-module header-processor lib/* > runtime-sha256.txt
cd /src
sha256sum experiments/pof-handover/kite-wire.hpp experiments/pof-handover/pof-frame.hpp experiments/pof-handover/header-processor.cpp experiments/pof-handover/module.cpp experiments/pof-handover/build-module.sh \
    src/ndnSIM/statim/state/*.[ch]pp > /out/source-sha256.txt
