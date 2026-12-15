// SPDX-License-Identifier: GPL-3.0-or-later
// Additional ns-3 linking permission: see LICENSE.md.

#include "ns3/ndnSIM/statim/control/local-route-controller.hpp"
#include "ns3/simulator.h"

#include <stdexcept>

namespace ns3
{
namespace ndn
{
namespace statim
{

LocalRouteController::LocalRouteController()
    : m_controllerDelay(Seconds(1.0)), m_entryLifetime(Seconds(0)), m_controllerRetryTimeout(Seconds(0)),
      m_controllerRetryLimit(3), m_generationGuardEnabled(false)
{
}

size_t LocalRouteController::fibSize() const
{
  return m_routes.size();
}

void LocalRouteController::setEntryLifetime(Time lifetime)
{
  if (lifetime < Seconds(0))
    throw std::invalid_argument("Route lifetime must be nonnegative");
  m_entryLifetime = lifetime;
}

bool LocalRouteController::getHighestSeenSeq(const ::ndn::Name& prefix, uint64_t& seq) const
{
  return m_routes.highestSeen(prefix, seq);
}

bool LocalRouteController::applyTraceUpdate(const ::ndn::Name& prefix,
                                            const std::vector<uint8_t>& nameHashes,
                                            size_t prefixLen, uint16_t portNumber, uint64_t seq,
                                            ::ndn::time::microseconds ttl)
{
  if (ttl < ::ndn::time::microseconds::zero())
    throw std::invalid_argument("Routing-protocol lifetime must be nonnegative");
  const Time suppliedLifetime = MicroSeconds(ttl.count());
  if (suppliedLifetime > Seconds(0) && m_entryLifetime > Seconds(0) &&
      suppliedLifetime != m_entryLifetime)
    throw std::invalid_argument("Configured route lifetime differs from the routing-protocol lifetime");
  const Time lifetime = suppliedLifetime > Seconds(0) ? suppliedLifetime : m_entryLifetime;
  const Time routeExpiry = lifetime > Seconds(0) ? Simulator::Now() + lifetime : Seconds(0);

  const TimePoint tableDeadline = lifetime > Seconds(0)
      ? StateClock::now() + ::ndn::time::nanoseconds(lifetime.GetNanoSeconds())
      : TimePoint::max();
  if (!m_routes.learn(prefix, {seq, portNumber, routeExpiry.GetNanoSeconds()}, tableDeadline,
                      m_generationGuardEnabled))
  {
    ++m_counters.staleTraceUpdatesRejected;
    return false;
  }

  ++m_counters.tempUpdates;
  auto ltIt = m_lifetimeTimers.find(prefix);
  if (ltIt != m_lifetimeTimers.end())
  {
    Simulator::Cancel(ltIt->second);
    m_lifetimeTimers.erase(ltIt);
  }
  if (lifetime > Seconds(0))
  {
    m_lifetimeTimers[prefix] = Simulator::Schedule(
        lifetime, &LocalRouteController::expireEntryBySeq, this, prefix, seq);
  }
  if (m_flowTableSyncRequestCb)
  {
    ++m_counters.controlPackets;

    ControlMessage msg(ControlMessageType::PACKET_IN, nameHashes, prefixLen, portNumber, prefix,
                       seq, routeExpiry);

    // Replace any pending request for this prefix and cancel its retry timer.
    if (m_controllerRetryTimeout > Seconds(0))
    {
      auto pIt = m_pendingControllerRequests.find(prefix);
      if (pIt != m_pendingControllerRequests.end())
      {
        Simulator::Cancel(pIt->second.timer);
        m_pendingControllerRequests.erase(pIt);
      }
      PendingControllerRequest rec;
      rec.seq = seq;
      rec.retriesLeft = m_controllerRetryLimit;
      rec.msg = msg;
      rec.timer = Simulator::Schedule(m_controllerRetryTimeout, &LocalRouteController::onControllerRetryTimeout, this,
                                      prefix, seq);
      m_pendingControllerRequests[prefix] = rec;
    }
    // Publish pending state before dispatch: a synchronous completion can then
    // cancel and erase the whole transaction, including its retry timer.
    m_flowTableSyncRequestCb(msg);
  }

  return true;
}

bool LocalRouteController::handleControlResponse(const ControlMessage& message)
{
  if (message.type != ControlMessageType::SYNC_ACK)
  {
    return false;
  }
  switch (m_routes.confirm(message.prefix, message.seq, message.routeExpiry.GetNanoSeconds(),
                           Simulator::Now().GetNanoSeconds(), m_generationGuardEnabled))
  {
  case PendingRoutes::Confirmation::NoPending:
    ++m_counters.noPendingSyncAcksRejected;
    return false;
  case PendingRoutes::Confirmation::Stale:
    ++m_counters.staleSyncAcksRejected;
    return false;
  case PendingRoutes::Confirmation::Expired:
    ++m_counters.expiredSyncAcksRejected;
    return false;
  case PendingRoutes::Confirmation::Accepted:
    ++m_counters.syncCompletions;
    break;
  }

  auto ltIt = m_lifetimeTimers.find(message.prefix);
  if (ltIt != m_lifetimeTimers.end())
  {
    Simulator::Cancel(ltIt->second);
    m_lifetimeTimers.erase(ltIt);
  }

  auto pIt = m_pendingControllerRequests.find(message.prefix);
  if (pIt != m_pendingControllerRequests.end())
  {
    Simulator::Cancel(pIt->second.timer);
    m_pendingControllerRequests.erase(pIt);
  }
  if (m_syncCompleteCb)
  {
    m_syncCompleteCb(message.prefix);
  }

  return true;
}

void LocalRouteController::expireEntryBySeq(const ::ndn::Name& prefix, uint64_t seq)
{
  if (m_routes.withdraw(prefix, seq))
  {
    auto pending = m_pendingControllerRequests.find(prefix);
    if (pending != m_pendingControllerRequests.end() && pending->second.seq == seq)
    {
      Simulator::Cancel(pending->second.timer);
      m_pendingControllerRequests.erase(pending);
    }
  }
  m_lifetimeTimers.erase(prefix);
}

// Retry the pending request up to its budget, then withdraw temporary state.
// An installed flow-table route keeps the same logical lease deadline.
// Each retry belongs to the current pending sequence number for its prefix.
void LocalRouteController::onControllerRetryTimeout(const ::ndn::Name& prefix, uint64_t seq)
{
  auto pIt = m_pendingControllerRequests.find(prefix);
  if (pIt == m_pendingControllerRequests.end() || pIt->second.seq != seq)
  {
    return; // superseded or already completed
  }
  auto current = m_routes.find(prefix);
  if (current == nullptr || current->generation != seq)
  {
    // Release the pending record superseded by a newer prefix update.
    m_pendingControllerRequests.erase(pIt);
    return;
  }

  if (pIt->second.retriesLeft > 0)
  {
    --pIt->second.retriesLeft;
    ++m_counters.controllerRetries;
    ++m_counters.controlPackets; // repeated data-plane-initiated control request
    const ControlMessage retry = pIt->second.msg;
    if (m_flowTableSyncRequestCb)
    {
      m_flowTableSyncRequestCb(retry);
    }
    // An idempotent completion can be delivered synchronously by the callback.
    // Re-find the pending transaction before scheduling its next retry.
    pIt = m_pendingControllerRequests.find(prefix);
    if (pIt != m_pendingControllerRequests.end() && pIt->second.seq == seq)
    {
      pIt->second.timer = Simulator::Schedule(m_controllerRetryTimeout, &LocalRouteController::onControllerRetryTimeout,
                                              this, prefix, seq);
    }
    return;
  }

  // Exhausted retries withdraw the temporary entry and its pending metadata.
  // A flow-table entry installed by a successful FlowMod retains its own
  // expiry deadline, including when its completion notice was lost.
  ++m_counters.temporaryRouteWithdrawals;
  std::cerr << "[TEMPORARY_ROUTE_WITHDRAWAL] t=" << Simulator::Now().GetSeconds() << " prefix=" << prefix
            << " seq=" << seq << " retry_limit=" << m_controllerRetryLimit << std::endl;
  m_routes.withdraw(prefix, seq);
  auto ltIt = m_lifetimeTimers.find(prefix);
  if (ltIt != m_lifetimeTimers.end())
  {
    Simulator::Cancel(ltIt->second);
    m_lifetimeTimers.erase(ltIt);
  }
  m_pendingControllerRequests.erase(pIt);
}

} // namespace statim
} // namespace ndn
} // namespace ns3
