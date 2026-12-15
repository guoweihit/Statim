# Statim simulations and software POF switch experiments

[中文](README.zh-CN.md)

Statim studies data-plane-initiated routing during producer mobility in Named Data Networking (NDN).
It applies routing decisions locally while a controller installs the corresponding routes asynchronously.
This repository contains the software forwarding model, wired ns-3/ndnSIM scenarios, functional checks, optional software profiling, and experiment tools.

Start with the [experiment guide](docs/experiments.md) for building, configuring, running, and analyzing the experiments.
[Design and implementation](docs/model.md) explains the forwarding and update paths.
The [end-to-end POFSwitch experiment](experiments/pof-handover/README.md) runs the shared C++ state tables with six software routers and measures producer handover in Docker.

The experiment code and configurations in this release match those used for the 2026-11-23 dataset. The dataset identifies the measured source snapshot by its file hashes in `metadata/source-files.json`. The full simulation uses `experiments/config-evaluation.ini` with `--profile full`.
Section 7.1 reviews earlier PINet measurements. Sections 7.2–7.9 cover simulations and functional checks. Section 7.10 reports the independent software POF switch experiment.

| Path | Contents |
| --- | --- |
| `src/ndnSIM/statim/` | Statim model, applications, scenarios, and checks |
| `experiments/config.ini`, [config-evaluation.ini](experiments/config-evaluation.ini) | Baseline settings and a complete configurable simulation example |
| `experiments/` | Run and analysis programs |
| `docs/` | Design description and experiment guide |

[BASELINE](BASELINE.md) records the build environment and fixed dependency versions.
[Third-party software](THIRD-PARTY.md) lists source locations and original notices.
[LICENSE](LICENSE.md) states the terms for Statim contributions.
