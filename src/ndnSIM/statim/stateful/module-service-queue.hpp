// SPDX-License-Identifier: GPL-3.0-or-later
// Additional ns-3 linking permission: see LICENSE.md.

#ifndef STATIM_MODULE_SERVICE_QUEUE_HPP
#define STATIM_MODULE_SERVICE_QUEUE_HPP

#include <algorithm>
#include <cmath>
#include <cstdint>
#include <deque>
#include <stdexcept>

namespace ns3 {
namespace ndn {
namespace statim {

// One FIFO per module. Each reserved completion time occupies one slot,
// including the visit currently in service.
class ModuleServiceQueue
{
public:
  ModuleServiceQueue(uint32_t visitsPerSecond, uint32_t slots)
    : m_capacity(slots)
  {
    if (visitsPerSecond == 0 || visitsPerSecond > 1000000000 || slots == 0)
      throw std::invalid_argument("Invalid module service rate or queue capacity");
    m_serviceNs = std::llround(1e9 / visitsPerSecond);
  }

  // Returns the time until this visit finishes, or -1 for a full queue.
  int64_t admit(int64_t now)
  {
    while (!m_finishes.empty() && m_finishes.front() <= now)
      m_finishes.pop_front();
    if (m_finishes.size() >= m_capacity)
      return -1;
    const auto start = m_finishes.empty() ? now : m_finishes.back();
    m_finishes.push_back(start + m_serviceNs);
    return m_finishes.back() - now;
  }

private:
  uint32_t m_capacity;
  int64_t m_serviceNs;
  std::deque<int64_t> m_finishes;
};

} // namespace statim
} // namespace ndn
} // namespace ns3
#endif // STATIM_MODULE_SERVICE_QUEUE_HPP
