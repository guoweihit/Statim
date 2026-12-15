// SPDX-License-Identifier: GPL-3.0-or-later
// Additional ns-3 linking permission: see LICENSE.md.

#ifndef STATIM_MODULE_OVERLOAD_OBSERVER_HPP
#define STATIM_MODULE_OVERLOAD_OBSERVER_HPP

#include "ns3/ndnSIM/apps/ndn-app.hpp"
#include "ns3/simulator.h"

namespace ns3 {

// Observe the producer's emitted trace and its response to the first ordinary
// Interest at the new attachment. The app emits Data at the Interest RX tick.
struct ModuleOverloadObserver
{
  Time handover;
  uint32_t newAp;
  std::string firstTraceName;
  int64_t firstInterestNs = -1;

  ModuleOverloadObserver(Time t, uint32_t ap) : handover(t), newAp(ap) {}

  void sentTrace(std::shared_ptr<const ::ndn::Interest> interest, Ptr<ndn::App>, std::shared_ptr<ndn::Face>)
  {
    if (Simulator::Now() >= handover && firstTraceName.empty())
      firstTraceName = interest->getName().toUri();
  }

  void sentData(std::shared_ptr<const ::ndn::Data> data, Ptr<ndn::App>, std::shared_ptr<ndn::Face>)
  {
    if (firstInterestNs < 0 && Simulator::Now() >= handover &&
        data->getName().at(-1).toSequenceNumber() == newAp)
      firstInterestNs = Simulator::Now().GetNanoSeconds();
  }
};

} // namespace ns3
#endif // STATIM_MODULE_OVERLOAD_OBSERVER_HPP
