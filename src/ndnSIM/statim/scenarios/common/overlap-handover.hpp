// SPDX-License-Identifier: GPL-3.0-or-later
// Additional ns-3 linking permission: see LICENSE.md.
#ifndef STATIM_OVERLAP_HANDOVER_HPP
#define STATIM_OVERLAP_HANDOVER_HPP

#include "ns3/ndnSIM/apps/ndn-app.hpp"
#include "ns3/ndnSIM/helper/ndn-app-helper.hpp"
#include "wired-handover.hpp"
#include <algorithm>
#include <array>
#include <cstdint>
#include <limits>

namespace ns3 {
namespace overlap {

// The producer sends one Data for every processed ordinary Interest. Count
// those responses independently of the producer's ReceivedInterests trace.
struct ProducerCounts
{
  uint32_t stride = 0;
  std::array<uint64_t, 4> responses{};

  void report() const
  {
    const char* ingress[] = {"R4", "R3", "R6", "R1"};
    for (size_t i = 0; i < responses.size(); ++i)
      std::cerr << "[OVERLAP_PRODUCER] ingress=" << ingress[i]
                << " responses=" << responses[i] << "\n";
  }
};

inline void CountProducerData(ProducerCounts* counts, std::shared_ptr<const ::ndn::Data> data,
                              Ptr<ndn::App>, std::shared_ptr<ndn::Face>)
{
  const auto& name = data->getName();
  if (name.size() == 5 && name.getPrefix(3) == ::ndn::Name("/rv/alice/photo")) {
    const auto i = name.at(-2).toSequenceNumber() / counts->stride;
    NS_ABORT_MSG_IF(i >= counts->responses.size(), "Producer response outside the four ingress ranges");
    ++counts->responses[i];
  }
}

inline void AddIngressLinks(PointToPointHelper& links, const NodeContainer& nodes)
{
  links.Install(nodes.Get(8), nodes.Get(2));  // R3
  links.Install(nodes.Get(9), nodes.Get(5));  // R6
  links.Install(nodes.Get(10), nodes.Get(0)); // R1
}

inline void AddIngressPositions(Ptr<ListPositionAllocator> positions)
{
  positions->Add(Vector(220, 200, 0));
  positions->Add(Vector(220, 100, 0));
  positions->Add(Vector(0, 220, 0));
}

inline void InterestEvent(std::string label, std::shared_ptr<const ::ndn::Interest> interest,
                          Ptr<ndn::App>, std::shared_ptr<ndn::Face>)
{
  const auto& name = interest->getName();
  if (name.size() == 4 && name.getPrefix(3) == ::ndn::Name("/rv/alice/photo"))
    std::cout << label << "," << Simulator::Now().GetNanoSeconds() << ","
              << name.at(-1).toSequenceNumber() << "\n";
}

inline void DataEvent(std::shared_ptr<const ::ndn::Data> data, Ptr<ndn::App>,
                      std::shared_ptr<ndn::Face>)
{
  std::cout << "D," << Simulator::Now().GetNanoSeconds() << ","
            << data->getName().at(-1).toSequenceNumber() << "\n";
}

inline ApplicationContainer InstallConsumers(ndn::AppHelper& helper, const NodeContainer& nodes,
                                            double frequency, double stopTime, ProducerCounts& counts)
{
  ApplicationContainer consumers;
  const unsigned int hosts[] = {6, 8, 9, 10};
  // Both CBR consumers send immediately at start and then once per rounded clock interval.
  const auto period = Seconds(1.0 / frequency).GetTimeStep();
  const auto duration = (Seconds(stopTime - 2.0) - Seconds(1.0)).GetTimeStep();
  NS_ABORT_MSG_IF(period <= 0 || duration <= 0, "Invalid four-consumer CBR window");
  const auto count = 1 + (duration - 1) / period; // Stop excludes its own tick.
  NS_ABORT_MSG_IF(count > std::numeric_limits<int32_t>::max() / 3,
                  "The fourth ingress StartSeq must fit the signed 32-bit application attribute");
  const auto stride = std::max<uint32_t>(100000, static_cast<uint32_t>(count));
  counts.stride = stride;
  if (stride != 100000)
    std::cout << "S,0," << stride << "\n";
  for (unsigned int i = 0; i < 4; ++i)
  {
    // Disjoint suffix ranges identify requests from R4, R3, R6 and R1.
    helper.SetAttribute("StartSeq", IntegerValue(i * stride));
    auto app = helper.Install(nodes.Get(hosts[i]));
    NS_ABORT_MSG_IF(!app.Get(0)->TraceConnectWithoutContext("TransmittedInterests",
                    MakeBoundCallback(&InterestEvent, std::string("I"))), "Missing consumer Tx trace");
    NS_ABORT_MSG_IF(!app.Get(0)->TraceConnectWithoutContext("ReceivedDatas",
                    MakeCallback(&DataEvent)), "Missing consumer Data trace");
    consumers.Add(app);
  }
  return consumers;
}

inline void ScheduleSecondMove(const NodeContainer& nodes, Ptr<Node> mobile,
                               const ApplicationContainer& producer, Time first, Time second,
                               void (*move)(Ptr<Node>, Ptr<Node>), ProducerCounts& counts)
{
  NS_ABORT_MSG_IF(!producer.Get(0)->TraceConnectWithoutContext("ReceivedInterests",
                  MakeBoundCallback(&InterestEvent, std::string("P"))), "Missing producer Rx trace");
  NS_ABORT_MSG_IF(!producer.Get(0)->TraceConnectWithoutContext("TransmittedDatas",
                  MakeBoundCallback(&CountProducerData, &counts)), "Missing producer Data trace");
  wiredhandover::FailP2PLink(mobile, nodes.Get(1));
  std::cout << "B," << first.GetNanoSeconds() << ",6\n"
            << "C," << second.GetNanoSeconds() << ",2\n";
  Simulator::Schedule(second, move, nodes.Get(5), nodes.Get(1));
}

} // namespace overlap
} // namespace ns3
#endif
