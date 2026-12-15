// SPDX-License-Identifier: GPL-3.0-or-later
// Additional ns-3 linking permission: see LICENSE.md.
#ifndef STATIM_PATH_BACKBONE_HPP
#define STATIM_PATH_BACKBONE_HPP

#include "ns3/core-module.h"
#include "ns3/point-to-point-module.h"

#include "parameter-list.hpp"

namespace ns3 {
namespace pathstudy {

// The profile applies only to the chain. Access links retain the scenario defaults.
inline void
InstallBackbone(const NodeContainer& chain, const std::string& delays, const std::string& rates)
{
  const auto edges = chain.GetN() - 1;
  const auto delay = scenario::PerPosition(delays, edges, 10);
  const auto rate = scenario::PerPosition(rates, edges, 1000);
  PointToPointHelper links;
  for (uint32_t i = 0; i < edges; ++i) {
    if (!delays.empty() || !rates.empty()) {
      const auto bitsPerSecond = std::llround(rate[i] * 1e6);
      NS_ABORT_MSG_IF(bitsPerSecond <= 0, "Backbone rate must be positive");
      links.SetChannelAttribute("Delay", TimeValue(NanoSeconds(std::llround(delay[i] * 1e6))));
      links.SetDeviceAttribute("DataRate", DataRateValue(DataRate(bitsPerSecond)));
    }
    const auto devices = links.Install(chain.Get(i), chain.Get(i + 1));
    TimeValue appliedDelay;
    DataRateValue appliedRate;
    devices.Get(0)->GetChannel()->GetAttribute("Delay", appliedDelay);
    devices.Get(0)->GetAttribute("DataRate", appliedRate);
    std::cerr << "[BACKBONE] edge=" << i << " delay_ns=" << appliedDelay.Get().GetNanoSeconds()
              << " rate_bps=" << appliedRate.Get().GetBitRate() << std::endl;
  }
}

} // namespace pathstudy
} // namespace ns3
#endif
