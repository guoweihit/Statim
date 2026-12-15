// SPDX-License-Identifier: GPL-3.0-or-later
// Additional ns-3 linking permission: see LICENSE.md.
#ifndef STATIM_OVERLAP_FORWARDING_HPP
#define STATIM_OVERLAP_FORWARDING_HPP

#include "parameter-list.hpp"
#include "ns3/ndnSIM/statim/forwarding-engine.hpp"
#include "ns3/ndnSIM/model/ndn-l3-protocol.hpp"

namespace ns3 {
namespace overlap {

inline void ConfigureRouters(const NodeContainer& routers, bool traceSameFace,
                             const std::string& install, const std::string& confirm)
{
  const auto installMs = scenario::PerPosition(install, routers.GetN(), 0);
  const auto confirmMs = scenario::PerPosition(confirm, routers.GetN(), 0);
  for (unsigned i = 0; i < routers.GetN(); ++i)
  {
    auto engine = routers.Get(i)->GetObject<ndn::L3Protocol>()->getStatimEngine();
    if (!install.empty())
      engine->setControllerDelay(NanoSeconds(std::llround(installMs[i] * 1e6)));
    if (!confirm.empty())
      engine->setControllerLegDelays(Seconds(0), Seconds(0), NanoSeconds(std::llround(confirmMs[i] * 1e6)));
    if (traceSameFace)
      engine->setSameFaceObserver([i](const ::ndn::Interest& interest, uint16_t port) {
        const auto& name = interest.getName();
        if (name.size() == 4 && name.getPrefix(3) == ::ndn::Name("/rv/alice/photo"))
          std::cerr << "H," << Simulator::Now().GetNanoSeconds() << "," << i+1 << ","
                    << name.at(-1).toSequenceNumber() << "," << interest.getNonce()
                    << ",SAME_PORT," << port << "," << port << "\n";
      });
  }
}

using PortLookup = int (*)(Ptr<Node>, Ptr<Node>);

inline void RecordRoutes(NodeContainer nodes, Ptr<Node> mobile, bool useTemporary,
                         Time until, PortLookup findPort)
{
  const ::ndn::Name probe("/rv/alice/photo/route-probe");
  std::cout << "F," << Simulator::Now().GetNanoSeconds();
  for (unsigned i = 0; i < 6; ++i)
  {
    auto router = nodes.Get(i);
    auto engine = router->GetObject<ndn::L3Protocol>()->getStatimEngine();
    std::set<uint16_t> ports;
    auto temporary = engine->getStatefulModule().getTemporaryFib().findLongestPrefix(probe);
    if (useTemporary && temporary)
    {
      for (const auto& hop : temporary->getNextHops())
        ports.insert(hop.first);
    }
    else
    {
      const auto lookup = engine->getSwitch().diagnoseFibLookup(ndn::statim::PacketHeader(probe));
      if (lookup.matched)
        ports.insert(lookup.outputPort);
    }
    std::cout << ",";
    for (auto port : ports)
    {
      for (unsigned j = 0; j < nodes.GetN(); ++j)
        if (static_cast<int>(port) == findPort(router, nodes.Get(j)))
          std::cout << j+1 << "|";
      if (static_cast<int>(port) == findPort(router, mobile))
        std::cout << "P|";
    }
  }
  std::cout << "\n";
  if (Simulator::Now() + MilliSeconds(10) <= until)
    Simulator::Schedule(MilliSeconds(10), &RecordRoutes, nodes, mobile, useTemporary, until, findPort);
}

} // namespace overlap
} // namespace ns3
#endif
