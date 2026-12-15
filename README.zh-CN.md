# Statim 仿真与软件 POF 交换机实验

[English](README.md)

Statim 研究命名数据网络（Named Data Networking，NDN）中生产者移动时由数据平面发起的路由更新。
它在本地应用路由决策，同时由控制器异步安装对应路由。
本仓库包含软件转发模型、有线 ns-3/ndnSIM 场景、功能检查、可选的软件性能剖析和实验工具。

从[实验指南](docs/experiments.zh-CN.md)开始，完成构建、配置、运行和分析。
[设计与实现](docs/model.zh-CN.md)介绍转发及更新路径。
[POFSwitch 端到端实验](experiments/pof-handover/README.zh-CN.md)在 Docker 中以六台软件路由器运行共享的 C++ 状态表，测量生产者切换。

本版本的实验代码和配置与生成 2026-11-23 数据集所用的代码和配置一致。数据集通过 `metadata/source-files.json` 中的文件哈希标识实测源码快照。完整仿真使用 `experiments/config-evaluation.ini` 和 `--profile full`。
论文第 7.1 节回顾前作的 PINet 测量。第 7.2–7.9 节对应仿真与功能检查，第 7.10 节对应独立的软件 POF 交换机实验。

| 路径 | 内容 |
| --- | --- |
| `src/ndnSIM/statim/` | Statim 模型、应用、场景和检查 |
| `experiments/config.ini`、[config-evaluation.ini](experiments/config-evaluation.ini) | 基准实验参数和可编辑的完整仿真配置 |
| `experiments/` | 运行与分析程序 |
| `docs/` | 设计说明和实验指南 |

[基础版本说明](BASELINE.zh-CN.md)记录构建环境和固定依赖版本。
[第三方软件](THIRD-PARTY.zh-CN.md)列出源码位置及原始声明。
[许可说明](LICENSE.md)给出 Statim 贡献的使用条款。
