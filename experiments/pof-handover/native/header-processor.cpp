// SPDX-License-Identifier: GPL-3.0-or-later
// Boundary between a standard NFD UDP face and Statim Ethernet interfaces.
#include "pof-frame.hpp"
#include "kite-wire.hpp"
#include <ndn-cxx/lp/packet.hpp>
#include <memory>

namespace sw = statim_wire;

int loopbackSocket(uint16_t port)
{
  const int fd = socket(AF_INET, SOCK_DGRAM | SOCK_CLOEXEC, 0);
  sockaddr_in local{};
  local.sin_family = AF_INET;
  local.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
  local.sin_port = htons(port);
  if (fd < 0 || bind(fd, reinterpret_cast<sockaddr*>(&local), sizeof(local)) < 0)
    throw std::system_error(errno, std::generic_category(), "bind local UDP face");
  return fd;
}

ndn::Block networkPacket(const uint8_t* bytes, size_t size)
{
  ndn::Block packet(bytes, size);
  if (packet.type() != ndn::lp::tlv::LpPacket)
    return packet;
  ndn::lp::Packet lp(packet);
  if (lp.has<ndn::lp::NackField>() || !lp.has<ndn::lp::FragmentField>())
    return {};
  if (lp.has<ndn::lp::FragCountField>() && lp.get<ndn::lp::FragCountField>() != 1)
    throw std::length_error("fragmented LP packet on the local UDP face");
  auto fragment = lp.get<ndn::lp::FragmentField>();
  return ndn::Block(&*fragment.first, std::distance(fragment.first, fragment.second));
}

int main(int argc, char** argv)
try {
  if (argc < 3 || argc > 4)
    throw std::invalid_argument("header-processor ROLE IFACE [SECOND_IFACE]");
  const std::string role(argv[1]);
  const int udp = loopbackSocket(16363);
  const int control = loopbackSocket(16364);
  sockaddr_in nfd{};
  nfd.sin_family = AF_INET;
  nfd.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
  nfd.sin_port = htons(6363);
  std::vector<std::unique_ptr<sw::Ethernet>> links;
  std::vector<pollfd> watch{{udp,POLLIN,0},{control,POLLIN,0}};
  for (int i = 2; i < argc; ++i) {
    links.emplace_back(new sw::Ethernet(argv[i]));
    watch.push_back({links.back()->fd(),POLLIN,0});
  }
  std::ofstream log("/run-grid/" + role + "-edge.tsv");
  log.exceptions(std::ios::badbit | std::ios::failbit);
  std::ofstream kiteLog("/run-grid/" + role + "-kite.tsv");
  kiteLog.exceptions(std::ios::badbit | std::ios::failbit);
  // The producer observes the last hop after the switch has executed its lookup.
  std::ofstream routes;
  if (role == "producer") {
    routes.exceptions(std::ios::badbit | std::ios::failbit);
    routes.open("/run-grid/producer-interest-routes.tsv");
    routes << "time_ns\tface\ttemporary_generation\tinstalled_generation\tname\n";
  }
  size_t active = 0;
  uint64_t encapsulated = 0, decapsulated = 0, rejected = 0, linkControl = 0;
  const auto flush = [&] {
    log.flush();
    if (routes.is_open()) routes.flush();
    std::ofstream counters("/run-grid/" + role + "-bridge-counters.json");
    counters.exceptions(std::ios::badbit | std::ios::failbit);
    counters << "{\"encapsulated\":" << encapsulated << ",\"decapsulated\":" << decapsulated
             << ",\"rejected\":" << rejected << ",\"link_control\":" << linkControl << "}\n";
  };
  auto record = [&](int64_t t, char direction, size_t face, const ndn::Block& packet, const ndn::Name& name) {
    const auto uri=name.toUri();
    log << t << '\t' << direction << '\t' << face+1 << '\t' << packet.type()
        << '\t' << uri << '\n';
    if (sw::isKiteName(name)) {
      const auto stamp=sw::requestTime(name);
      if (packet.type()==ndn::tlv::Interest) {
        const ndn::kite::Request req{ndn::Interest(packet)};
        if (!req.getExpiration()) throw std::runtime_error("KITE expiration missing");
        kiteLog << t << '\t' << direction << '\t' << face+1 << "\trequest\t"
                << stamp << '\t' << req.getExpiration()->count() << '\t' << req.getProducerPrefix() << '\t' << uri << std::endl;
      }
      else {
        const ndn::kite::Ack ack{ndn::Data(packet)};
        const auto& pa=*ack.getPrefixAnnouncement();
        kiteLog << t << '\t' << direction << '\t' << face+1 << "\tack\t"
                << stamp << '\t' << pa.getExpiration().count() << '\t' << pa.getAnnouncedName() << '\t' << uri << std::endl;
      }
    }
  };
  std::ofstream("/run-grid/" + role + "-bridge.ready") << "udp4://127.0.0.1:16363\n";
  while (true) {
    if (poll(watch.data(), watch.size(), -1) < 0) {
      if (errno == EINTR) continue;
      throw std::system_error(errno, std::generic_category(), "poll");
    }
    if (watch[1].revents & POLLIN) {
      sockaddr_in peer{}; socklen_t peerLen=sizeof(peer);
      char cmd[64]{};
      auto len=recvfrom(control,cmd,sizeof(cmd)-1,0,reinterpret_cast<sockaddr*>(&peer),&peerLen);
      if (len < 0) throw std::system_error(errno,std::generic_category(),"bridge control");
      const std::string op(cmd,static_cast<size_t>(len));
      if (op=="a") active=0;
      else if (op=="b" && links.size()==2) active=1;
      else if (op=="flush") flush();
      else throw std::invalid_argument("unknown bridge command");
      if (sendto(control,"ok",2,0,reinterpret_cast<sockaddr*>(&peer),peerLen)!=2)
        throw std::system_error(errno,std::generic_category(),"bridge acknowledgement");
    }
    std::array<uint8_t, 4096> bytes{};
    if (watch[0].revents & POLLIN) {
      sockaddr_in peer{}; socklen_t peerLen=sizeof(peer);
      const auto count=recvfrom(udp,bytes.data(),bytes.size(),MSG_TRUNC,reinterpret_cast<sockaddr*>(&peer),&peerLen);
      if (count<=0 || static_cast<size_t>(count)>bytes.size() || peer.sin_port!=nfd.sin_port ||
          peer.sin_addr.s_addr!=nfd.sin_addr.s_addr) continue;
      try {
        const auto body = networkPacket(bytes.data(),count);
        if (!body.hasWire()) { ++linkControl; continue; }
        if (body.type()!=ndn::tlv::Interest && body.type()!=ndn::tlv::Data) { ++rejected; continue; }
        if (body.size() + sw::HeaderSize - 14 > 1500) { ++rejected; continue; }
        const auto name = sw::packetName(body);
        sw::Header head;
        head.hashes = sw::nameHashes(name);
        record(sw::monotonicNs(),'T',active,body,name);
        links[active]->send(head,&body);
        ++encapsulated;
      }
      catch (const ndn::tlv::Error&) { ++rejected; }
      catch (const std::invalid_argument&) { ++rejected; }
      catch (const std::out_of_range&) { ++rejected; }
      catch (const std::length_error&) { ++rejected; }
    }
    for (size_t i=0; i<links.size(); ++i) {
      if (!(watch[i+2].revents & POLLIN)) continue;
      size_t length; int64_t tick; sw::Header head;
      if (!links[i]->receive(bytes,length,head,tick) || head.stage!=sw::Net || head.flag!=sw::Traffic) continue;
      try {
        const ndn::Block body(bytes.data()+sw::HeaderSize,length-sw::HeaderSize);
        if (body.type()!=ndn::tlv::Interest && body.type()!=ndn::tlv::Data) { ++rejected; continue; }
        const auto name = sw::packetName(body);
        if (sw::nameHashes(name)!=head.hashes) { ++rejected; continue; }
        record(tick,'R',i,body,name);
        if (routes.is_open() && body.type() == ndn::tlv::Interest && !sw::isKiteName(name)) {
          routes << tick << '\t' << i+1 << '\t' << head.generation << '\t'
                 << head.installed << '\t' << name.toUri() << '\n';
        }
        if (i!=active) continue;
        if (sendto(udp,body.wire(),body.size(),0,reinterpret_cast<sockaddr*>(&nfd),sizeof(nfd))!=
            static_cast<ssize_t>(body.size())) throw std::system_error(errno,std::generic_category(),"deliver to NFD");
        ++decapsulated;
      }
      catch (const ndn::tlv::Error&) { ++rejected; }
      catch (const std::invalid_argument&) { ++rejected; }
      catch (const std::out_of_range&) { ++rejected; }
    }
  }
}
catch (const std::exception& e) { std::cerr << e.what() << '\n'; return 1; }
