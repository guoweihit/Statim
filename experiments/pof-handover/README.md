# End-to-end producer handover on POFSwitch

[中文](README.zh-CN.md)

Section 7.10 (Fig. 19) measures producer handover as a function of added switch–controller RTT. Both configurations use the same POFSwitch, C++ stateful module and PCTRL application. The dual-FIB forwarding switch (`enabled`) controls whether ordinary Interests can use the temporary FIB first. Both configurations learn routes and submit updates.

[Container builds and dependencies](containers/) · [C++ sources](native/) · [Testbed programs](testbed/) · [Result analysis](analysis/)

## Devices and forwarding

| Device | Processes and connections |
| --- | --- |
| R1–R6 | Each router container runs one USTC POFSwitch and one C++ Statim module. A veth pair connects the switch's module port to the module's Ethernet socket. |
| Controller | PCTRL manages the six switches over six TCP connections. A passive capture records POF messages in both directions. |
| RV | `kiterv /rv` serves the rendezvous prefix through R1. |
| Producer | `kiteproducer -r /rv -p /alice/photo -l 5000` announces the mobile prefix `/rv/alice/photo`. NDN Traffic Generator serves ordinary Data under `/rv/alice/photo/data`. The active attachment moves from R3 to R6. |
| Consumer | The NDN Traffic Generator client sends ordinary Interests through R4 and receives the returned Data. A separate process schedules the trials. |

Each device has its own network namespace. Before switch startup, a temporary installer uses the Docker engine's PID namespace with `SYS_ADMIN` and `NET_ADMIN` to create the veth pairs. The six backbone links (R1–R2, R2–R3, R4–R5, R5–R6, R2–R5 and R3–R6) and four host access links each have 10 ms delay and 1 Gbit/s capacity per direction. An internal Docker control bridge connects only the routers and controller. Each run has a Docker volume for logs and Unix sockets that carry workload commands, link switches and progress events.

On each endpoint, applications use a Unix face on the KITE authors' NFD and ndn-cxx stack (both based on 0.6.6). A header processor bridges NFD's loopback UDP face to Statim Ethernet, preserving the NDN wire bytes. Its ingress header carries the low byte of CRC-32 over each of the first four name-component TLVs. The POF table matches the first three hashes for the mobile prefix and wildcards the fourth. On egress the header processor checks and removes the header. All measured packets fit in a single access frame. [Header processor](native/header-processor.cpp) · [POF rules](testbed/grid_control.py)

The Linux module and simulator share the PIT, temporary FIB and pending-route code for Data matching, next-hop lookup, generation replacement and confirmation. POFSwitch stamps the ingress port, executes the flow tables and returns readback results. The module uses the port map and the KITE Ack's return path to learn the new next hop. [Shared state code](../../src/ndnSIM/statim/state) · [Linux module](native/module.cpp) · [Build script](native/build-module.sh)

The native router models a single mobile prefix with one authoritative next hop. Its frame carries an 8-bit port number. For multiple PIT return ports the module emits one frame per port. Distinct business names exercise the shared PIT without a content store. The PIT prunes expired ingress records on aggregation. Unanswered names can persist until shutdown, and late ordinary Data can match an existing record. Learning from a KITE Ack requires a live ingress for its exact Trace Interest. Interpret timings for this short handover workload. Sustained occupancy and forwarding throughput require separate measurements. Ordinary Interests with the same name and a different nonce record another ingress and continue to route lookup. A repeat of the stored nonce is suppressed.

Each cold start generates separate signing identities for the producer and RV. The RV verifies the Request against the producer certificate and returns a signed Ack containing a signed PrefixAnnouncement. The Statim module verifies both signatures and takes the lease from the announcement. The 32-bit POF generation field orders updates using the signed Request timestamp in milliseconds relative to the cold-start origin. Interface logs retain the full name and original timestamp. [RV validation rule](testbed/rv.conf)

PCTRL tracks the latest accepted generation for each switch. It ignores older requests and rechecks the generation before submitting a FlowMod. Once submitted, the FlowMod travels on the switch's ordered TCP connection. An older write can therefore take effect after PCTRL accepts a newer generation and before the newer write reaches the switch. PCTRL sends the generation and its absolute deadline with the FlowMod. The switch checks this deadline when admitting the rule and whenever its native masked lookup selects that generation. At or after the deadline the rule cannot serve an Interest. The switch repeats lookup against the remaining rules, including the default parent. A confirming readback precedes the completion notice. At high RTT, the one-second retry timer can leave several probes in flight. The lease times use the shared kernel monotonic clock of this testbed.

## Measurement protocol

The seven settings add 0, 50, 100, 250, 500, 1,000 or 2,000 ms to the controller round-trip time (RTT). Before TCP setup, each router and the controller apply half the delay on their outgoing control interfaces. A Packet-In and its returning FlowMod encounter the two halves. The controller processes each update on arrival. In ns-3, the same seven values set the interval from update submission to flow-table installation. On the switches, installation also incurs host processing and queuing delays.

The full sweep uses 30 matched pairs per setting. Each handover starts ten fresh containers and six control connections, giving 420 independent starts. Paired runs share a nominal Interest emission phase. At each setting, 15 pairs start with forwarding enabled and 15 with it disabled. A fixed seed randomizes the order of the seven settings for each pair.

Before the move, each router measures three ICMP RTTs to the controller. Probes exercise the old authoritative entries at R1, R2 and R3. The producer renews the old trace and the consumer verifies an ordinary Interest/Data round trip. The corresponding ns-3 move occurs at a seeded time between 20 and 21 s.

Time zero is recorded when the producer and its access routers finish closing the old link and opening the new link in both directions. The scheduler targets 10 ms after re-attachment for the first `SIGINT` to `kiteproducer` and schedules the next signals at 2 s intervals. See `producer.jsonl` for actual transmission times. The `-r` and `-p` arguments select the RV prefix and producer suffix, and `-l` sets the 5 s lease in milliseconds. This version parses `-i` with periodic rescheduling disabled. Ordinary traffic runs at a target 1,000 Interests/s without retransmissions, with a 1,024-byte Data payload, and continues for about 10 s after the move.

The primary latency ends when the first ordinary Interest reaches the producer's new interface. The interface timestamp is taken in userspace after the socket read and includes receive-queue and scheduling delay. The producer application independently timestamps delivery. The first new-attachment Data is the earliest verified consumer callback whose matching Data left the producer’s new interface, including requests that entered on the old interface. The analysis matches interface and application observations by name using the shared Linux kernel's monotonic clock. [Endpoint observations](testbed/endpoint_records.py)

## Reproduce

Run the commands from `experiments/pof-handover/` with Python 3.8 or later, Git and a Linux/amd64 Docker engine with BuildKit. Docker Desktop in Linux-container mode is also supported. Fetching the locked Ubuntu packages for the control image from an empty cache also requires host `curl`. Choose build and result directories outside the source checkout.

```sh
python -B prepare.py /path/to/build
```

Preparation fetches the pinned upstream sources, checks their digests, builds the switch and native programs, and records source and runtime hashes. Each run records the Docker image IDs. Ubuntu package versions can vary when rebuilding the device or SDK base image. Each delay trial records the Docker engine version, kernel, operating system, architecture and CPU count in `run-meta.json`. The controller inventory records the CPU models visible inside the engine. Use a fresh build directory after editing the shared sources or Linux adapter. In the compiler container's source manifest, `experiments/pof-handover/<file>` refers to `native/<file>` in this directory.

Choose `smoke` for one matched pair at 100 ms added RTT. The `paper` command runs `control_delay_campaign.py`, `analyze_delay.py` and `summarize_delay.py` for the full sweep.

```sh
python -B reproduce.py smoke /path/to/build /path/to/results/smoke
python -B reproduce.py paper /path/to/build /path/to/results/sweep
```

For a separate lease-boundary check, `python -B tests/check_lease_switch.py /path/to/build /path/to/results/lease-check` schedules a FlowMod close to its deadline on the 2,000 ms control path. The check records the switch's rejection, its handling of the previous generation and the next successful installation.

To inspect one pair at each RTT setting, run acquisition and extraction directly.

```sh
python -B control_delay_campaign.py /path/to/build /path/to/results/check --pairs-per-delay 1
python -B analyze_delay.py /path/to/results/check /path/to/results/check/analysis
```

Acquisition is sequential by default. Parallel workers take disjoint Docker CPU sets via `--worker-cpus`. Both runs of a pair use the same set. At campaign creation the three runtime image IDs are fixed. Each arm launches those IDs, and reuse and extraction verify them along with the source fingerprints. If the first arm fails a technical check, its partner waits for a successful retry. Each attempt retains its logs, start and end times, and exit status. A completion receipt includes the trial in the measurement. Its `protocol_status` and `protocol_findings` separately record the protocol outcome. Confirmed violations retain their endpoint measurements. A trial with no recovery in the window is also retained. An unresolved attempt after reattachment prevents automatic replacement. A documented acquisition fault can be excluded by retaining the original files and saving `technical-exclusion.json` in the attempt directory with its `archive_sha256` and `reason`. The low-level `run.py --paper-order` flag preserves the ordering of the older diagnostic protocol. Use `reproduce.py paper` for this sweep.

For the full sweep, pass the simulation package's `analysis-full/summary.csv` to `summarize_delay.py` to include the ns-3 comparison and NFD-KITE reference. Plot either summary with `render_control_delay.py`, which uses `pdflatex` and `pdftoppm`.

```sh
python -B summarize_delay.py /path/to/results/sweep/analysis /path/to/analysis-full/summary.csv
python -B render_control_delay.py /path/to/results/sweep/analysis
```

## Results

In the 2026-11-23 dataset, `run-pof/analysis/curve-summary.csv` gives the per-setting statistics for Fig. 19. The adjacent `trials.csv` gives both endpoints for each handover. The rendering command produces the plot files listed below.

**Southbound route-update traffic.** `control-updates.csv` covers only the first round (420 handovers × 4 routers). For all five rounds, read the initial trace and four refresh generations on the new attachment (`trace_sent`, `face=b`) from `producer.jsonl` in each `raw.zip`. Match complete POF messages in `southbound.pcap` by switch and generation after TCP reassembly.
Sum the POF lengths of `CONTROL` requests, authoritative `FlowMod` writes and `VERIFY` probes, readbacks and completion notices. Include repeated verification. Exclude reset and expiry checks, Ethernet and IP/TCP headers and retransmitted TCP bytes. Divide each configuration’s total by 210 and then by 1,000 for mean kB per handover. See [reassembly](analysis/timed_pof.py) and [update matching](analysis/control_chain.py).

The curve shows the mean at each added RTT with pointwise 95% Student's *t* confidence intervals. The inset expands the scale for dual-FIB forwarding enabled. If any run has not delivered an Interest within 10 s, all settings use a 10 s restricted mean, counting unrecovered runs at 10 s and reporting recovery counts. Data latency averages use the observed callbacks in each cell. Read the recovered and observed counts with each mean. Each pair contributes one slope per forwarding mode across the seven settings.

`lease_evidence=switch_clock` identifies runs checked at the actual switch lookup. For earlier runs, `receiver_bounds` uses the module's lookup request and downstream receipt to bound that instant. A positive `lease_proven_expired_hops` counts observed deadline violations. A hop whose interval straddles the deadline alone cannot establish a violation.

For offline extraction, keep `design.json` and the attempt hierarchy with each selected `run-meta.json`, `complete.json` and `raw.zip`. Keep `attempt-timing.json` to recover the interval between attempts. Paths below are relative to the sweep output directory.

| Output | Contents |
| --- | --- |
| `design.json` and `raw/rtt-*/pair-*/{on,off}/attempt-*/` | Trial order, source fingerprints, devices, CPU sets, measured RTTs, endpoint records and bidirectional POF captures |
| `producer-kite.tsv`, `rv-kite.tsv`, `*-kite-app.log`, `official-kite.json` in each raw archive | Signed Request names, timestamps and leases, RV validations, and producer Ack receipts |
| `*-edge.tsv`, `*-app.tsv`, `endpoint-checks.json` in each raw archive | Interface and application timestamps and delivery times matched by name |
| `analysis/attempts.csv` | Inclusion status, reason, observed endpoints and protocol findings for each attempt |
| `analysis/pair-order.csv` | Planned and observed first arm, selected attempt identifiers, difference between workload start times, difference in first post-move issue offsets, and interval between attempts when recorded |
| `analysis/trials.csv` | First Interest at the producer interface and application, first Data at the consumer application, observed path, per-hop lookup source and requests issued in the four-second window |
| `analysis/control-updates.csv` | Per-router timing for the first Request sent after reattachment. A node that learns only on a later refresh has empty first-round fields |
| `analysis/control-diagnostics.csv` | Measured control RTTs, control egress drops and per-router update timings |
| `R*-switch-leases.tsv` in each raw archive | Switch-local lease checks at FlowMod admission and actual lookup. Match the signed generation, absolute deadline and observed downstream tag. |
| `producer-interest-routes.tsv` in a new raw archive | R6 temporary/installed generation on the physical Interest delivered to the producer, keyed by timestamp, interface and name. Older NFD archives preserve the Data egress in `producer-edge.tsv`. Absent R6 generations are reported as unknown. |
| `analysis/write-timing-check.csv` | Disabled-mode arrival estimates from the R5 and R6 FlowMod submissions, remaining control delay, and two or one remaining data hops, respectively |
| `analysis/paired-gains.csv`, `analysis/pair-slopes.csv`, `analysis/comparison.json` | Within-pair latency differences and fitted latency change per millisecond of added control delay |
| `analysis/curve-summary.csv` and figures in `analysis/` | Plotted values and endpoint means. `fig-pof-control-delay.tex` is the PGFPlots figure. `control-delay-curve.tex`, `control-delay-curve.pdf` and `control-delay-curve.png` are the standalone source, vector figure and preview. |

The archive checks both directions of both attachment links and matches each scheduled post-move KITE signal to a signed Request leaving the producer. `trace_signal_lateness_ms` and `trace_wire_lateness_ms` report per-round offsets from the target. One Traffic Generator client sends across the move. At actual reattachment + 10.1 s, the scheduler signals that client to issue its final Interest. It keeps its face open until that Interest receives Data, a Nack or a timeout under the upstream count-limited protocol. The archive checks that traffic started before the move, covered the final second and continued through 10 s, and reconciles the sequence numbers and callback counts with the client report. Older archives identify the evidence they contain. A short observation cannot establish ten-second censoring. Each trial reports issue counts in ten one-second bins and maximum issue gaps over the full window, the first four seconds and the period preceding recovery. A full second of silence spans 1,000 nominal issue opportunities and is flagged as `one_second_gap`. The trial is retained. Such a workload cannot establish ten-second censoring for an unrecovered endpoint.

For the first recovered Interest, `r5_first_forward_vs_install` compares selection at R5, receipt at R6 and installation of that generation at R5. `overlaps_install` means installation fell between selection and receipt, so the order of physical transmission and installation is unresolved. For FlowMods already in flight when PCTRL accepts a newer generation, `inflight_installs` records the submission, newer acceptance and installation timestamps, together with observed business hops forwarded using the installed rule. The per-setting totals appear in `control-diagnostics.csv` as `inflight_install_count` and `inflight_forwarded_hops`.

Features Reply identifies each switch connection. Packet-In messages, when present, must agree. The control PCAP timestamps each frame with the capture process's realtime clock after the socket read. Capture intervals include receive queuing. Switch installation, table lookup and endpoint latencies are recorded separately on the kernel monotonic clock.

## Sources and acknowledgements

The endpoint build compiles `kiterv` and `kiteproducer` directly from the KITE authors' sources and pins the NDN Traffic Generator version. [Endpoint source versions](containers/endpoint_sources.py) · [Official KITE applications](https://github.com/KITE-2018/kite-ndn-tools/tree/432ff9932b38599af933484c8b7c5f612ffe948b/tools/kite) · [ndn-cxx license](https://github.com/KITE-2018/kite-ndn-cxx/blob/2a674e2bab42a39d0731b0a30c4d49369b084c1c/COPYING.md)

We thank the USTC INFINITE Laboratory for providing PCTRL and making the POFSwitch implementation available. The build fetches the pinned upstream sources and links a local [lease check](containers/upstream/statim-lease.c) into POFSwitch. The local PCTRL adapter passes the generation and deadline in the FlowMod cookie fields. The repository includes the source lock, build recipe and upstream notices. Huawei source files in POFSwitch retain their redistribution notices. USTC's PCTRL extensions carry Apache-2.0, and bundled components retain their own notices. The PCTRL NOTICE also requests a citation and acknowledgement in papers using the implementation. [Source lock](containers/upstream/source-lock.json) · [Notices](containers/upstream/notices) · [POFSwitch](https://github.com/USTC-INFINITELAB/POFSwitch/tree/df183be8fc3b20395bba29b41bdbbbfc1fb111bb) · [PCTRL](https://github.com/USTC-INFINITELAB/PCTRL/tree/3cf06f93b35ad52545ef7de0997b1c44074add03) · [Li et al., IEEE Network, 2017](https://doi.org/10.1109/MNET.2017.1600030NM)
