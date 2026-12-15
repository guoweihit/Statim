# POFSwitch 端到端生产者切换实验

[English](README.md)

论文第 7.10 节（图 19）测量附加交换机–控制器往返时延对生产者切换的影响。两种配置采用相同的 POFSwitch、C++ 有状态模块和 PCTRL。双 FIB 转发开关（`enabled`）决定普通 Interest 能否优先使用临时 FIB 中的下一跳。两种配置均学习并提交路由。

[容器构建与依赖](containers/) · [C++ 源码](native/) · [测试床程序](testbed/) · [结果分析](analysis/)

## 设备与转发

| 设备 | 进程与连接 |
| --- | --- |
| R1 至 R6 | 每个路由器容器运行一个 USTC POFSwitch 和一个 C++ Statim 模块。容器内的一对 veth 将交换机的模块端口接到模块的以太网套接字。 |
| 控制器 | PCTRL 通过六条 TCP 连接管理六台交换机，控制网卡上的被动抓包记录双向 POF 消息。 |
| RV | `kiterv /rv` 经 R1 为会合点前缀提供服务。 |
| 生产者 | `kiteproducer -r /rv -p /alice/photo -l 5000` 公告移动前缀 `/rv/alice/photo`。NDN Traffic Generator 在 `/rv/alice/photo/data` 子前缀下应答普通业务。有效接入从 R3 切换到 R6。 |
| 消费者 | NDN Traffic Generator 客户端经 R4 发出普通 Interest 并接收返回的 Data。同容器内的独立进程安排试次。 |

各设备使用独立的网络命名空间。交换机启动前，一次性布线工具通过 Docker 引擎的 PID 命名空间及 `SYS_ADMIN`、`NET_ADMIN` 权限创建 veth 对。六条骨干链路（R1–R2、R2–R3、R4–R5、R5–R6、R2–R5、R3–R6）和四条主机接入链路的每个方向均配置 10 ms 时延和 1 Gbit/s 速率。Docker 内部控制网络只连接路由器与控制器。每次运行使用一个 Docker 卷保存日志和 Unix 套接字，调度进程借此下发业务指令、控制链路通断并接收进度通知。

各端系统运行 KITE 作者的 NFD 和 ndn-cxx 分支（基础版本均为 0.6.6）。应用通过 Unix face 接入 NFD，header processor 将回环 UDP face 桥接到 Statim 以太网接口，保留原始 NDN 报文字节。入域时对前四个名称分量的 TLV 编码分别计算 CRC-32，取低八位写入报头。POF 表项匹配移动前缀的前三个分量哈希，通配第四个字段。出域时，header processor 校验并剥离报头。实验报文均可装入单个接入帧。[报头处理器](native/header-processor.cpp) · [POF 匹配规则](testbed/grid_control.py)

Linux 模块与仿真版共用 PIT、临时 FIB 和待确认路由代码，处理 Data 匹配、临时下一跳查找、代次替换及确认清理。POFSwitch 标记实际入端口、执行流表并返回探测读回结果。模块根据端口映射和 KITE Ack 的返回路径学习新的下一跳。[共用状态代码](../../src/ndnSIM/statim/state) · [Linux 模块](native/module.cpp) · [编译脚本](native/build-module.sh)

原生路由器针对单一移动前缀维护一个权威下一跳，帧上携带 8 位端口号。PIT 返回多个端口时，模块逐端口发送。普通请求使用不同名称，经过共享 PIT，路由器不设 CS。该 PIT 在同名 Interest 聚合时清理过期入面记录，无应答的不同名字可一直保留到设备关闭，迟到的普通 Data 仍可能匹配。KITE Ack 触发学习还须有精确同名且未到期的 TI 入面。本实验测量短时切换。持续负载下的状态占用和转发吞吐量需单独测量。 同名普通 Interest 若 nonce 不同，聚合其入面后仍继续查路，相同 nonce 的重复请求会被抑制。

每次冷启动为生产者和 RV 分别生成签名身份。RV 使用生产者证书验证 Request，返回含签名前缀通告的签名 Ack。Statim 模块核验两层签名，并从通告取得租期。32 位 POF 代次字段使用签名 Request 时间戳相对冷启动原点的毫秒差对更新排序，接口日志保留完整名称和原始时间戳。[RV 验签规则](testbed/rv.conf)

PCTRL 按交换机记录最新受理的代次，忽略过时请求，并在提交 FlowMod 前再次检查代次。已提交的 FlowMod 经对应交换机的 TCP 连接按序送达。因此，仍在途的旧写可以在 PCTRL 受理新代之后、新写到达交换机之前生效。PCTRL 在 FlowMod 中携带代次及其绝对截止时刻。交换机在写入生效时检查期限，原生掩码查表选中该代时也核对它自身的期限。达到截止时刻后，该代不能用于转发，交换机在其余规则中重新匹配，包括默认父路。完成通知以实际读回为依据，高 RTT 下 1 s 的重试计时器可能使多个读回探测同时在途。各设备使用测试床共享内核的单调时钟检查租期。

## 测量方法

控制通信的附加往返时延（RTT）取 0、50、100、250、500、1,000 和 2,000 ms。建立 TCP 连接前，每台路由器和控制器各在控制网卡出口施加一半时延。上行 Packet-In 和返回的 FlowMod 各经历其中一半，控制器在收到请求时处理更新。仿真用相同的七个数值设置从提交更新到流表安装生效的时延。软件交换机的实测安装时间还包括主机处理和排队。

完整扫描在每档测量 30 对。每次切换重新启动十个容器并建立六条控制连接，共 420 次独立启动。每对试验的名义 Interest 发送相位相同。每档各有 15 对先开启、15 对先关闭双 FIB 转发，各对的七个取点按固定随机种子打乱顺序。

切换前，每台路由器各测三次至控制器的 ICMP RTT。通过探测核实 R1、R2 和 R3 的旧权威表项后，生产者刷新旧路径上的示踪状态，消费者验证旧路径上的普通 Interest/Data 往返。对应的 ns-3 实验由随机种子确定移动时刻，位于第 20 至 21 s 之间。

生产者与接入路由器双向关闭旧链路、双向开通新链路，完成时记为计时零点。调度进程以重新接入后 10 ms 为首次向 `kiteproducer` 发送 `SIGINT` 的目标时间，此后每 2 s 调度一次。实际发包时刻见 `producer.jsonl`。`-r` 和 `-p` 分别指定 RV 前缀和生产者后缀，`-l` 以毫秒设置 5 s 租期。该版本接受 `-i` 参数，源码中周期重调度语句已注释。普通业务的目标速率为每秒 1,000 个 Interest，消费者关闭重传，Data 载荷为 1,024 字节，切换后持续发包约 10 s。

主要指标为首个普通 Interest 到达生产者新接口的时刻与计时零点之差。接口时标取自用户态套接字读包返回处，包含收包排队与调度时间。生产者应用另行记录交付时刻。新位置首个 Data 取实际从生产者新接口发出、到达消费者且摘要通过校验的最早回调，即使对应 Interest 从旧接口进入也计入。接口和应用读取同一 Linux 内核的单调时钟，分析时按报文名称关联记录。[端点观测处理](testbed/endpoint_records.py)

## 复现

从 `experiments/pof-handover/` 运行以下命令。宿主端需要 Python 3.8 或以上、Git 和支持 BuildKit 的 Linux/amd64 Docker 引擎，也可使用 Linux 容器模式的 Docker Desktop。从空缓存下载控制器镜像所需的锁定 Ubuntu 软件包还需要宿主机上的 `curl`。构建缓存与结果目录均置于源码树之外。

```sh
python -B prepare.py /path/to/build
```

构建脚本获取固定版本的上游源码，核验摘要，编译交换机和原生程序，并记录源码与运行产物的哈希值。每次运行记录实际 Docker 镜像 ID。重新构建设备或 SDK 基础镜像时，Ubuntu 软件包版本可能随软件源变化。每次时延试验的 `run-meta.json` 记录 Docker 引擎版本、内核、操作系统、架构和 CPU 数，控制器设备清单记录引擎内可见的 CPU 型号。修改共用源码或 Linux 适配层后，应使用新的构建目录。编译容器源码清单中的 `experiments/pof-handover/<file>` 对应本目录下的 `native/<file>`。

快速检查选用 `smoke`，在附加 RTT 为 100 ms 时测量一对开关配置。完整扫描选用 `paper`，它依次调用 `control_delay_campaign.py`、`analyze_delay.py` 和 `summarize_delay.py`。

```sh
python -B reproduce.py smoke /path/to/build /path/to/results/smoke
python -B reproduce.py paper /path/to/build /path/to/results/sweep
```

可另行运行 `python -B tests/check_lease_switch.py /path/to/build /path/to/results/lease-check`，在 2,000 ms 的控制路径上安排一次临近截止才提交的 FlowMod。该检查记录交换机拒绝逾期写入、处理上一代规则和成功安装后续代次的过程。

若要在每个 RTT 取点各测一对，可直接调用采集与提取脚本。

```sh
python -B control_delay_campaign.py /path/to/build /path/to/results/check --pairs-per-delay 1
python -B analyze_delay.py /path/to/results/check /path/to/results/check/analysis
```

采集默认顺序执行。并行时，用 `--worker-cpus` 指定互不相交的 Docker CPU 集合，每对的两次运行使用同一集合。采集开始时固定三类运行镜像的实际 ID，各臂按 ID 启动，续跑和合并时同时核验镜像和源码指纹。若计划中的首臂技术失败，该对的次臂在首臂重试成功后才启动。每次尝试保留日志、起止时刻与退出状态。完成收据表示该次采集可纳入统计。`protocol_status` 和 `protocol_findings` 单独记录协议结果。有端点计时和确证的协议违反时，保留该次及其时延；十秒内未恢复也保留。已经移动而证据不充分的尝试标为未决，续跑会停在该尝试。查明为采集技术故障后，可在原尝试目录保存 `technical-exclusion.json`，写入 `archive_sha256` 和 `reason`，并保留原始文件。底层 `run.py --paper-order` 保留较早诊断协议的顺序，本扫描的完整入口是 `reproduce.py paper`。

对完整扫描，可将仿真数据包中的 `analysis-full/summary.csv` 传给 `summarize_delay.py`，加入 ns-3 对照结果和 NFD-KITE 参考值。两种汇总结果均可用 `render_control_delay.py` 绘图，该脚本需要 `pdflatex` 和 `pdftoppm`。

```sh
python -B summarize_delay.py /path/to/results/sweep/analysis /path/to/analysis-full/summary.csv
python -B render_control_delay.py /path/to/results/sweep/analysis
```

## 结果解读

2026-11-23 数据包的 `run-pof/analysis/curve-summary.csv` 给出图 19 的逐档统计量，`trials.csv` 包含两个端点的逐次观测。下表列出的绘图文件由单独的绘图命令生成。

**南向路由更新流量。** `control-updates.csv` 只列首次更新（420 次切换 × 4 台路由器）。统计全部五轮时，从每次 `raw.zip` 内的 `producer.jsonl` 取得新接口上的首次示踪及四次刷新代次（`trace_sent`，`face=b`）。按交换机和代次匹配 `southbound.pcap` 中经 TCP 重组的完整 POF 消息。
累加 `CONTROL` 请求、权威表项的 `FlowMod` 和标有 `VERIFY` 的探针、读回及完成通知，计入重复验证。排除重置和到期检查、以太网及 IP/TCP 头和 TCP 重传字节。每种配置的总字节数除以 210，再除以 1,000，得到每次切换的平均 kB 数。参见[消息重组](analysis/timed_pof.py)和[路由更新匹配](analysis/control_chain.py)。

曲线给出各档附加 RTT 下的平均切换时延及逐点 95% Student *t* 置信区间，内嵌图放大启用双 FIB 转发时的时延刻度。若任一试验在 10 s 内未观察到 Interest 到达新接口，各档均采用 10 s 的限制平均时延，窗口内未恢复的样本计为 10 s，并报告恢复次数。Data 首达均值仅以该档该臂有回调的试次为分母，引用均值时应同时读取恢复数和实际观测数。每对试验分别根据开启和关闭时的七个取点拟合斜率。

`lease_evidence=switch_clock` 表示已在交换机实际查表时核对租期。早期归档的 `receiver_bounds` 以模块发起查询和下游收包的时刻限定查表区间。`lease_proven_expired_hops` 统计能够证实的逾期转发次数。单凭区间横跨截止时刻，无法判定该跳逾期。

离线提取需保留 `design.json`、各入选尝试所在的目录层级及其中的 `run-meta.json`、`complete.json` 和 `raw.zip`。保留 `attempt-timing.json` 可重算两次尝试的间隔。下表路径均相对于扫描输出目录。

| 输出 | 内容 |
| --- | --- |
| `design.json` 和 `raw/rtt-*/pair-*/{on,off}/attempt-*/` | 试验顺序、源码指纹、设备、CPU 集合、实测 RTT、端点记录和双向 POF 抓包 |
| 各原始归档中的 `producer-kite.tsv`、`rv-kite.tsv`、`*-kite-app.log`、`official-kite.json` | 签名 Request 的名称、时间戳和租期，RV 验签记录和生产者收到的 Ack |
| 各原始归档中的 `*-edge.tsv`、`*-app.tsv`、`endpoint-checks.json` | 接口与应用各自的时间戳，以及按名称关联的交付时间 |
| `analysis/attempts.csv` | 每次冷启动的纳入状态、处置原因、端点观测及协议发现 |
| `analysis/pair-order.csv` | 计划与实际先启动的臂、入选尝试编号、两个工作负载的起始时差，两臂重接入后首个请求的实发时间偏差，以及有记录时两次尝试之间的间隔 |
| `analysis/trials.csv` | 普通 Interest 首达生产者接口和应用的时间、首个 Data 到达消费者应用的时间、实际路径、逐跳查表来源和四秒窗口内发出的请求 |
| `analysis/control-updates.csv` | 跟踪重新接入后第一份 Request 对应代次在各路由器的更新时序。仅在后续刷新时学到路由的节点，首轮相关字段留空 |
| `analysis/control-diagnostics.csv` | 实测控制 RTT、控制网卡出口丢包及各路由器的更新耗时 |
| 各原始归档中的 `R*-switch-leases.tsv` | 交换机在接纳 FlowMod 和实际查表时记录本机时刻、代次和绝对期限，可与下游帧的实际标签关联。 |
| 新原始归档中的 `producer-interest-routes.tsv` | 生产者实际收到的 Interest 在 R6 的临时或已安装代次，按时标、接口及名字关联。较早的 NFD 归档可按 `producer-edge.tsv` 的 Data 出面重算。缺失的 R6 代次记为未知。 |
| `analysis/write-timing-check.csv` | 关闭双 FIB 转发时，依据 R5、R6 提交 FlowMod 的时刻、剩余控制时延和后续数据链路（分别为两跳和一跳）估算的首达时间 |
| `analysis/paired-gains.csv`、`analysis/pair-slopes.csv`、`analysis/comparison.json` | 配对时延差及附加控制时延每增加 1 ms 所对应的切换时延变化斜率 |
| `analysis/curve-summary.csv` 及 `analysis/` 下的图形文件 | 绘图数值与端点时延均值。`fig-pof-control-delay.tex` 为 PGFPlots 图形。`control-delay-curve.tex`、`control-delay-curve.pdf` 和 `control-delay-curve.png` 分别为独立源码、矢量图和预览图。 |

归档验收核对新、旧接入链路两端的门禁，并逐轮匹配重新接入后的计划触发、本地信号与生产者发出的签名请求。`trace_signal_lateness_ms` 和 `trace_wire_lateness_ms` 分别记录各轮信号和出接口时刻相对于计划的偏差。同一个 Traffic Generator 客户端跨切换持续发包。实际重接入后 10.1 s，调度进程通知客户端发出最后一条 Interest，客户端保持 Face 开放，按上游计数模式在该请求收到 Data、Nack 或超时后结束。验收要求重接入前已开始发包、窗口最后一秒仍有首发且末次首发覆盖 10 s，并将逐包序列号和回调数与客户端报告核对。旧归档注明可核验的范围，观测不足十秒的试次无法据以认定十秒内未恢复。 逐试次输出十个一秒区间的实际发包数、整窗、前四秒与首达前的最长发包空窗。整窗内连续至少一秒无首发相当于错过至少 1,000 个名义发包机会，标记为 `one_second_gap` 并保留观测；此类负载不能支撑未恢复样本的十秒截尾。

对首个恢复的 Interest，`r5_first_forward_vs_install` 对齐 R5 选路、R6 收包及 R5 同代规则安装的时刻。若安装落在选路和下游收包之间，记为 `overlaps_install`，此时只能限定物理出帧的时间区间。若 PCTRL 受理新代时旧 FlowMod 已经在途，`inflight_installs` 记录旧写提交、新代受理和旧写安装的时刻，以及实际使用该规则的业务转发跳数。各档合计见 `control-diagnostics.csv` 中的 `inflight_install_count` 和 `inflight_forwarded_hops`。

Features Reply 给出连接所属的交换机，出现 Packet-In 时再核对其设备号。控制 PCAP 的时标取自抓包进程读包后的实时时钟。该时钟域内的观察间隔包括接收排队；交换机的安装时刻、查表时刻及端点切换时延另由内核单调时钟记录。

## 依赖与致谢

端系统直接从 KITE 作者的源码编译 `kiterv` 和 `kiteproducer`，普通业务使用的 NDN Traffic Generator 也已固定版本。[端系统依赖版本](containers/endpoint_sources.py) · [KITE 官方应用源码](https://github.com/KITE-2018/kite-ndn-tools/tree/432ff9932b38599af933484c8b7c5f612ffe948b/tools/kite) · [ndn-cxx 许可](https://github.com/KITE-2018/kite-ndn-cxx/blob/2a674e2bab42a39d0731b0a30c4d49369b084c1c/COPYING.md)

感谢中国科学技术大学 INFINITE 实验室提供 PCTRL 并公开 POFSwitch 实现。构建时拉取固定版本的上游源码，并将本地的[租期检查](containers/upstream/statim-lease.c)链接到 POFSwitch。PCTRL 的本地适配通过 FlowMod 的 cookie 字段传递代次和截止时刻。仓库保留版本清单、构建脚本和上游原始声明。POFSwitch 中 Huawei 源文件保留原有再分发条款，PCTRL 的 USTC 扩展注明 Apache-2.0，其他组成部分沿用各自声明。PCTRL 的 NOTICE 还要求在使用该实现的论文中引用相关研究并致谢。[来源清单](containers/upstream/source-lock.json) · [上游声明](containers/upstream/notices) · [POFSwitch](https://github.com/USTC-INFINITELAB/POFSwitch/tree/df183be8fc3b20395bba29b41bdbbbfc1fb111bb) · [PCTRL](https://github.com/USTC-INFINITELAB/PCTRL/tree/3cf06f93b35ad52545ef7de0997b1c44074add03) · [Li 等，IEEE Network，2017](https://doi.org/10.1109/MNET.2017.1600030NM)
