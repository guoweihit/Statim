// SPDX-License-Identifier: GPL-3.0-or-later
#pragma once
#include <ndn-cxx/kite/request.hpp>
#include <ndn-cxx/kite/ack.hpp>
#include <ndn-cxx/security/command-interest-signer.hpp>
#include <ndn-cxx/security/verification-helpers.hpp>
#include <ndn-cxx/util/io.hpp>
#include <limits>

namespace statim_wire {

inline bool isKiteName(const ndn::Name& name)
{
  return name.size() > 2 && name[0] == ndn::name::Component("rv") &&
         name[1] == ndn::kite::KITE_KEYWORD;
}

inline uint64_t requestTime(const ndn::Name& name)
{
  return name.at(ndn::command_interest::POS_TIMESTAMP).toNumber();
}

// POF carries a 32-bit generation. The signed millisecond timestamp is represented
// losslessly relative to a common origin for the lifetime of these cold-start tables.
inline uint32_t wireGeneration(uint64_t timestamp, uint64_t origin)
{
  if (timestamp <= origin || timestamp-origin > std::numeric_limits<uint32_t>::max())
    throw std::out_of_range("KITE timestamp outside this cold start");
  return static_cast<uint32_t>(timestamp-origin);
}
}
