// SPDX-License-Identifier: GPL-3.0-or-later
// Additional ns-3 linking permission: see LICENSE.md.
#include "pending-routes.hpp"
#include <utility>

namespace ns3
{
namespace ndn
{
namespace statim
{

PendingRoutes::PendingRoutes(ClockFunction clock) : m_table(std::move(clock)) {}

const PendingRoutes::Route* PendingRoutes::find(const ::ndn::Name& prefix) const
{
  auto it = m_pending.find(prefix);
  return it == m_pending.end() ? nullptr : &it->second;
}

bool PendingRoutes::highestSeen(const ::ndn::Name& prefix, uint64_t& generation) const
{
  auto it = m_highest.find(prefix);
  if (it == m_highest.end())
    return false;
  generation = it->second;
  return true;
}

bool PendingRoutes::learn(const ::ndn::Name& prefix, const Route& route, TimePoint tableDeadline,
                          bool generationGuard)
{
  if (generationGuard) {
    uint64_t highest;
    if (highestSeen(prefix, highest) && route.generation <= highest)
      return false;
    m_highest[prefix] = route.generation;
  }
  auto pending = find(prefix);
  if (pending != nullptr) {
    if (route.generation <= pending->generation)
      return false;
    m_table.erase(prefix);
  }
  m_pending[prefix] = route;
  m_table.insertUntil(prefix, route.port, tableDeadline);
  return true;
}

PendingRoutes::Confirmation PendingRoutes::confirm(const ::ndn::Name& prefix, uint64_t generation,
                                                   int64_t deadlineNs, int64_t nowNs,
                                                   bool generationGuard)
{
  auto pending = find(prefix);
  if (pending == nullptr) {
    uint64_t highest;
    if (generationGuard && highestSeen(prefix, highest) && generation <= highest)
      return Confirmation::Stale;
    return Confirmation::NoPending;
  }
  // Preserve the unnumbered callback supported by the unguarded ns-3 model.
  if ((generationGuard || generation != 0) && generation != pending->generation)
    return Confirmation::Stale;
  if (pending->deadlineNs > 0 && nowNs >= pending->deadlineNs)
    return Confirmation::Expired;
  if (pending->deadlineNs != deadlineNs)
    return Confirmation::Stale;
  withdraw(prefix, pending->generation);
  return Confirmation::Accepted;
}

bool PendingRoutes::withdraw(const ::ndn::Name& prefix, uint64_t generation)
{
  auto it = m_pending.find(prefix);
  if (it == m_pending.end() || it->second.generation != generation)
    return false;
  m_table.erase(prefix);
  m_pending.erase(it);
  return true;
}

} // namespace statim
} // namespace ndn
} // namespace ns3
