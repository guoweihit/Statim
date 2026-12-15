// SPDX-License-Identifier: GPL-3.0-or-later
#pragma once
#include <ndn-cxx/interest.hpp>
#include <ndn-cxx/data.hpp>
#include <boost/crc.hpp>
#include <arpa/inet.h>
#include <linux/if_packet.h>
#include <net/ethernet.h>
#include <net/if.h>
#include <poll.h>
#include <sys/ioctl.h>
#include <sys/socket.h>
#include <time.h>
#include <unistd.h>

#include <algorithm>
#include <array>
#include <cerrno>
#include <cstring>
#include <fstream>
#include <iostream>
#include <map>
#include <sstream>
#include <stdexcept>
#include <string>
#include <system_error>
#include <vector>

namespace statim_wire {
constexpr uint16_t EtherType = 0x88b5;
constexpr size_t HeaderSize = 39; // Ethernet(14) and metadata(21) plus four name-component hashes.
constexpr uint8_t DomainKey = 7; // Identifies this POF pipeline, independent of the NDN name.
enum Stage : uint8_t { Net = 0x51, Lookup, Forward, Parent, Control, Ack, Probe, Witness, Reset };
enum Flag : uint8_t { Traffic, Verify, ResetCheck, ExpiryCheck, ResetReply, ExpiryReply, LeaseAuditFlush = 7 };
enum Event : uint8_t {
  InterestRx = 1,
  DataRx,
  InterestSent,
  DataSent,
  StaleFace,
  DuplicateNonce, // Event 6 in earlier binary archives.
  Unsolicited,
  Arrival
};
enum Path : uint8_t { Authority = 1, Temporary, Base, Reverse };

inline int64_t monotonicNs()
{
  timespec ts;
  if (clock_gettime(CLOCK_MONOTONIC, &ts) < 0)
    throw std::system_error(errno, std::generic_category(), "clock_gettime");
  return ts.tv_sec * INT64_C(1000000000) + ts.tv_nsec;
}



struct Header {
  uint8_t stage = Net, key = DomainKey, ingress = 0, port = 0, flag = Traffic;
  uint32_t generation = 0, installed = 0;
  uint64_t deadline = 0;
  std::array<uint8_t, 4> hashes{};
};

template <class T> T readBE(const uint8_t* p)
{
  T value = 0;
  for (size_t i = 0; i < sizeof(T); ++i)
    value = (value << 8) | p[i];
  return value;
}

template <class T> void writeBE(uint8_t* p, T value)
{
  for (size_t i = sizeof(T); i > 0; --i) {
    p[i - 1] = static_cast<uint8_t>(value);
    value >>= 8;
  }
}

inline std::array<uint8_t, 4> nameHashes(const ndn::Name& name)
{
  std::array<uint8_t, 4> result{};
  for (size_t i = 0; i < std::min(name.size(), result.size()); ++i) {
    const auto& component = name[i].wireEncode();
    boost::crc_32_type crc;
    crc.process_bytes(component.wire(), component.size());
    result[i] = static_cast<uint8_t>(crc.checksum());
  }
  return result;
}

inline ndn::Name packetName(const ndn::Block& body)
{
  if (body.type() == ndn::tlv::Interest) return ndn::Interest(body).getName();
  if (body.type() == ndn::tlv::Data) return ndn::Data(body).getName();
  if (body.type() == ndn::tlv::Name) return ndn::Name(body);
  throw std::invalid_argument("expected a name or an NDN network packet");
}

inline uint32_t sequenceComponent(const ndn::name::Component& c)
{
  if (c.isSequenceNumber()) {
    const auto n = c.toSequenceNumber();
    if (n > UINT32_MAX) throw std::out_of_range("sequence number");
    return static_cast<uint32_t>(n);
  }
  auto value = c.toUri(); // The upstream traffic client names packets with decimal components.
  if (value.empty() || value.find_first_not_of("0123456789") != std::string::npos)
    throw std::invalid_argument("non-numeric measurement sequence");
  const auto n = std::stoull(value);
  if (n > UINT32_MAX) throw std::out_of_range("sequence number");
  return static_cast<uint32_t>(n);
}

class Ethernet
{
public:
  explicit Ethernet(const std::string& iface)
  {
    m_fd = socket(AF_PACKET, SOCK_RAW | SOCK_CLOEXEC, htons(ETH_P_ALL));
    if (m_fd < 0)
      throw std::system_error(errno, std::generic_category(), "packet socket");
    sockaddr_ll addr{};
    addr.sll_family = AF_PACKET;
    addr.sll_protocol = htons(ETH_P_ALL);
    addr.sll_ifindex = if_nametoindex(iface.c_str());
    if (!addr.sll_ifindex || bind(m_fd, reinterpret_cast<sockaddr*>(&addr), sizeof(addr)) < 0)
      throw std::system_error(errno, std::generic_category(), "bind " + iface);
    ifreq req{};
    if (iface.size() >= IFNAMSIZ)
      throw std::invalid_argument("interface name too long");
    std::strcpy(req.ifr_name, iface.c_str());
    if (ioctl(m_fd, SIOCGIFHWADDR, &req) < 0)
      throw std::system_error(errno, std::generic_category(), "get MAC");
    std::fill_n(m_l2.begin(), 6, 0xff);
    std::memcpy(m_l2.data() + 6, req.ifr_hwaddr.sa_data, 6);
    writeBE<uint16_t>(m_l2.data() + 12, EtherType);
    int size = 1 << 20;
    if (setsockopt(m_fd, SOL_SOCKET, SO_RCVBUF, &size, sizeof(size)) < 0)
      throw std::system_error(errno, std::generic_category(), "receive buffer");
  }
  ~Ethernet() { close(m_fd); }
  Ethernet(const Ethernet&) = delete;
  int fd() const { return m_fd; }

  // Discard outgoing copies and unrelated Ethernet traffic on this specific veth.
  bool receive(std::array<uint8_t, 4096>& bytes, size_t& length, Header& h, int64_t& timestamp)
  {
    sockaddr_ll source{};
    socklen_t alen = sizeof(source);
    const auto n = recvfrom(m_fd, bytes.data(), bytes.size(), MSG_TRUNC,
                            reinterpret_cast<sockaddr*>(&source), &alen);
    timestamp = monotonicNs();
    if (n < 0)
      throw std::system_error(errno, std::generic_category(), "receive frame");
    if (source.sll_pkttype == PACKET_OUTGOING || static_cast<size_t>(n) < HeaderSize ||
        readBE<uint16_t>(bytes.data() + 12) != EtherType || bytes[15] != DomainKey)
      return false;
    if (static_cast<size_t>(n) > bytes.size())
      throw std::length_error("truncated experiment frame");
    length = static_cast<size_t>(n);
    h = {bytes[14],
         bytes[15],
         bytes[16],
         bytes[17],
         bytes[18],
         readBE<uint32_t>(&bytes[19]),
         readBE<uint32_t>(&bytes[23]),
         readBE<uint64_t>(&bytes[27])};
    std::copy_n(bytes.data() + 35, 4, h.hashes.begin());
    return true;
  }

  void send(const Header& h, const ndn::Block* body = nullptr)
  {
    std::array<uint8_t, 4096> buf{};
    const size_t len = HeaderSize + (body ? body->size() : 0);
    if (len > buf.size())
      throw std::length_error("outgoing experiment frame");
    std::copy(m_l2.begin(), m_l2.end(), buf.begin());
    buf[14] = h.stage;
    buf[15] = h.key;
    buf[16] = h.ingress;
    buf[17] = h.port;
    buf[18] = h.flag;
    writeBE(&buf[19], h.generation);
    writeBE(&buf[23], h.installed);
    writeBE(&buf[27], h.deadline);
    std::copy(h.hashes.begin(), h.hashes.end(), buf.begin() + 35);
    if (body)
      std::copy_n(body->wire(), body->size(), buf.begin() + HeaderSize);
    const size_t wireLen = std::max<size_t>(60, len);
    if (::send(m_fd, buf.data(), wireLen, 0) != static_cast<ssize_t>(wireLen))
      throw std::system_error(errno, std::generic_category(), "send frame");
  }

private:
  int m_fd;
  std::array<uint8_t, 14> m_l2{};
};

// Keys, node labels and event names come from this fixed testbed, never from
// packet strings. Numeric fields are JSON numbers (the legacy auditor reads them).
}
