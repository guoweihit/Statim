// SPDX-License-Identifier: GPL-3.0-or-later
// Additional ns-3 linking permission: see LICENSE.md.
#ifndef STATIM_PENDING_ROUTES_HPP
#define STATIM_PENDING_ROUTES_HPP

#include "temporary-forwarding-table.hpp"

namespace ns3
{
namespace ndn
{
namespace statim
{

// The simulator and the live adapter use their own clocks and timers. All
// deadline arguments to one instance are nanoseconds on the same clock;
// zero means no finite lease, as in the published ControlMessage.
class PendingRoutes
{
public:
  struct Route {
    uint64_t generation;
    Port port;
    int64_t deadlineNs;
  };
  enum class Confirmation { Accepted, NoPending, Stale, Expired };

  explicit PendingRoutes(ClockFunction clock = StateClock::now);
  bool learn(const ::ndn::Name& prefix, const Route& route, TimePoint tableDeadline,
             bool generationGuard);
  Confirmation confirm(const ::ndn::Name& prefix, uint64_t generation, int64_t deadlineNs,
                       int64_t nowNs, bool generationGuard);
  const Route* find(const ::ndn::Name& prefix) const;
  bool highestSeen(const ::ndn::Name& prefix, uint64_t& generation) const;
  bool withdraw(const ::ndn::Name& prefix, uint64_t generation);
  TemporaryForwardingTable& table() { return m_table; }
  const TemporaryForwardingTable& table() const { return m_table; }
  size_t size() const { return m_pending.size(); }

private:
  TemporaryForwardingTable m_table;
  std::map<::ndn::Name, Route> m_pending;
  std::map<::ndn::Name, uint64_t> m_highest;
};

} // namespace statim
} // namespace ndn
} // namespace ns3
#endif
