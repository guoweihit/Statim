// SPDX-License-Identifier: GPL-3.0-or-later
// Live Linux transport for the Statim state tables and route lifecycle.
#include "state/pending-interest-table.hpp"
#include "state/pending-routes.hpp"
#include <ndn-cxx/data.hpp>
#include "kite-wire.hpp"

#include "pof-frame.hpp"
namespace ss = ns3::ndn::statim;
namespace
{

using namespace statim_wire;
ss::TimePoint liveTime() { return ss::TimePoint(ndn::time::nanoseconds(monotonicNs())); }

struct Field {
  const char* key;
  std::string value;
  Field(const char* k, int64_t v) : key(k), value(std::to_string(v)) {}
  Field(const char* k, const std::string& v) : key(k), value("\"" + v + "\"") {}
};

class Module
{
public:
  Module(unsigned node, int controlFd, const std::string& out, unsigned parent,
         std::map<unsigned, std::string> peers)
      : m_link("m" + std::to_string(node)), m_control(controlFd), m_parent(parent),
        m_peers(std::move(peers)), m_role("R" + std::to_string(node)),
        m_events(out + "/" + m_role + ".jsonl"),
        m_packets(out + "/" + m_role + ".bin", std::ios::binary), m_pit(liveTime),
        m_routes(liveTime)
  {
    m_rvCert = ndn::io::load<ndn::security::v2::Certificate>(out + "/rv.cert");
    m_producerCert = ndn::io::load<ndn::security::v2::Certificate>(out + "/producer.cert");
    if (!m_rvCert || !m_producerCert) throw std::runtime_error("missing endpoint trust anchors");
    m_events.exceptions(std::ios::badbit | std::ios::failbit);
    m_packets.exceptions(std::ios::badbit | std::ios::failbit);
  }

  void run()
  {
    notify("started", {});
    pollfd fds[] = {{m_control, POLLIN, 0}, {m_link.fd(), POLLIN, 0}};
    for (;;) {
      if (poll(fds, 2, -1) < 0) {
        if (errno == EINTR)
          continue;
        throw std::system_error(errno, std::generic_category(), "poll");
      }
      if (fds[0].revents) {
        char command[512];
        const auto n = recv(m_control, command, sizeof(command), MSG_TRUNC);
        if (n == 0)
          return;
        if (n < 0 || static_cast<size_t>(n) >= sizeof(command))
          throw std::runtime_error("invalid scheduler command");
        if (!manage(std::string(command, n)))
          return;
      }
      if (fds[1].revents & (POLLERR | POLLHUP | POLLNVAL))
        throw std::runtime_error("packet socket unavailable");
      if (fds[1].revents & POLLIN)
        readFrame();
    }
  }

private:
  std::string event(const char* name, std::initializer_list<Field> fields)
  {
    std::ostringstream s;
    s << "{\"event\":\"" << name << "\",\"role\":\"" << m_role << "\",\"ns\":" << monotonicNs();
    for (const auto& f : fields)
      s << ",\"" << f.key << "\":" << f.value;
    s << "}";
    auto json = s.str();
    m_events << json << '\n';
    return json;
  }

  void notify(const char* name, std::initializer_list<Field> fields)
  {
    auto msg = event(name, fields);
    if (::send(m_control, msg.data(), msg.size(), MSG_NOSIGNAL) != static_cast<ssize_t>(msg.size()))
      throw std::system_error(errno, std::generic_category(), "notify scheduler");
  }

  void record(int64_t t, uint64_t seq, Event kind, uint8_t ingress, uint8_t port, uint8_t path,
              uint32_t gen = 0)
  {
#if __BYTE_ORDER__ != __ORDER_LITTLE_ENDIAN__
#error "The binary trace format requires a little-endian target"
#endif
    // Exact historical <QQBBBBI record; never serialize compiler struct padding.
    m_packets.write(reinterpret_cast<const char*>(&t), 8);
    m_packets.write(reinterpret_cast<const char*>(&seq), 8);
    const uint8_t fields[] = {kind, ingress, port, path};
    m_packets.write(reinterpret_cast<const char*>(fields), sizeof(fields));
    m_packets.write(reinterpret_cast<const char*>(&gen), 4);
  }

  bool manage(const std::string& command)
  {
    std::istringstream in(command);
    std::string op;
    in >> op;
    if (op == "stop")
      return false;
    if (op == "config") {
      unsigned enabled, burst;
      if (!(in >> m_trial >> enabled >> m_hold >> burst))
        throw std::runtime_error("config");
      if (burst != 0) throw std::runtime_error("unsupported legacy background burst");
      m_enabled = enabled != 0;
      if (!(in >> m_origin >> m_floor)) throw std::runtime_error("missing KITE clock origin");
      m_deadline = 0;
      m_pit = ss::PendingInterestTable(liveTime);
      m_routes = ss::PendingRoutes(liveTime);
      notify("configured", {{"trial", m_trial}});
    } else if (op == "reset") {
      Header h;
      h.stage = Reset;
      h.generation = m_floor;
      m_link.send(h);
    } else if (op == "branch_query") {
      uint32_t seq;
      if (!(in >> seq))
        throw std::runtime_error("branch_query");
      ndn::Name name = m_workload;
      name.appendSequenceNumber(seq);
      ndn::Interest i(name);
      i.setNonce(seq);
      i.setInterestLifetime(ndn::time::milliseconds(2000));
      m_pit.insert(i, 0);
      event("branch_query", {{"seq", seq}});
      Header h;
      h.stage = Lookup;
      h.installed = seq; // Lookup input correlation; the switch overwrites this field.
      h.hashes = nameHashes(name);
      m_link.send(h, &i.wireEncode());
    } else if (op == "flush") {
      Header flush;
      flush.stage = Lookup;
      flush.flag = LeaseAuditFlush;
      flush.generation = m_trial;
      m_link.send(flush);
      const std::string marker = "/run-grid/"+m_role+"-switch-leases.tsv.flush";
      const int64_t limit = monotonicNs()+2000000000LL;
      for (;;) {
        uint32_t trial;
        if (std::ifstream(marker) >> trial && trial==m_trial) break;
        if (monotonicNs()>=limit) throw std::runtime_error("missing switch audit flush");
        usleep(1000);
      }
      m_packets.flush();
      m_events.flush();
      notify("flushed", {{"trial", m_trial}});
    } else
      throw std::runtime_error("unknown scheduler command: " + op);
    return true;
  }

  void readFrame()
  {
    std::array<uint8_t, 4096> bytes;
    size_t len;
    int64_t t;
    Header h;
    if (!m_link.receive(bytes, len, h, t))
      return;
    if (h.stage == Probe) {
      Header p;
      p.stage = Lookup;
      p.hashes = nameHashes(m_prefix);
      p.flag = h.flag;
      p.generation = h.generation;
      p.deadline = h.deadline;
      m_link.send(p);
      return;
    }
    if (h.stage == Ack) {
      acknowledge(h, t);
      return;
    }
    if (h.stage != Net || h.flag != Traffic)
      return;
    if (!m_peers.count(h.ingress) || m_peers.at(h.ingress) == "m")
      throw std::runtime_error("invalid switch ingress stamp");
    ndn::Block body(bytes.data() + HeaderSize, len - HeaderSize);
    if (body.type() == ndn::tlv::Interest)
      interest(ndn::Interest(body), body, h, t);
    else if (body.type() == ndn::tlv::Data)
      data(ndn::Data(body), body, h, t);
    else
      throw std::runtime_error("unexpected NDN packet type");
  }

  void acknowledge(const Header& h, int64_t t)
  {
    uint64_t highest = m_floor;
    m_routes.highestSeen(m_prefix, highest);
    if (h.flag == ResetReply && h.generation == m_floor && !h.installed && h.port == m_parent) {
      notify("reset_verified", {{"g", h.generation}, {"port", h.port}});
      return;
    }
    if (h.flag == ExpiryReply && h.generation == highest && !h.installed && h.port == m_parent &&
        h.deadline == static_cast<uint64_t>(m_deadline) && t >= m_deadline) {
      m_routes.withdraw(m_prefix, h.generation);
      m_deadline = 0;
      notify(
          "expiry_verified",
          {{"g", h.generation}, {"port", h.port}, {"deadline", static_cast<int64_t>(h.deadline)}});
      return;
    }
    auto route = m_routes.find(m_prefix);
    if (h.flag == Verify && route && route->port == h.port && h.installed == h.generation &&
        m_routes.confirm(m_prefix, h.generation, h.deadline, t, true) ==
            ss::PendingRoutes::Confirmation::Accepted) {
      notify("confirmed", {{"g", h.generation},
                           {"port", h.port},
                           {"peer", m_peers.at(h.port)},
                           {"accepted_ns", t},
                           {"deadline", static_cast<int64_t>(h.deadline)}});
      return;
    }
    event("ignored_ack",
          {{"g", h.generation}, {"flag", h.flag}, {"tag", h.installed}, {"tr", m_trial}});
  }

  uint32_t sequence(const ndn::Name& name) const
  {
    const ndn::Name& prefix = m_workload;
    if (name.size() != prefix.size() + 1 || !prefix.isPrefixOf(name))
      return 0;
    try {
      return sequenceComponent(name.at(-1));
    }
    catch (const std::logic_error&) {
      return 0; // Other application names carry no numeric measurement label.
    }
  }

  void interest(const ndn::Interest& i, const ndn::Block& body, const Header& h, int64_t t)
  {
    const bool trace = isKiteName(i.getName());
    uint32_t seq = sequence(i.getName());
    if (trace) {
      if (!ndn::security::verifySignature(i,*m_producerCert)) return;
      try {
        const ndn::kite::Request request(i);
        if (request.getProducerPrefix()!=m_prefix || !request.getTimestamp()) return;
        seq = wireGeneration(request.getTimestamp()->count(),m_origin);
      }
      catch (const ndn::tlv::Error&) { return; }
      catch (const std::logic_error&) { return; }
    }
    if (!trace && seq != 0)
      record(t, seq, Arrival, h.ingress, h.port, h.generation ? Temporary : Authority,
             h.generation ? h.generation : h.installed);
    if (m_pit.insert(i, h.ingress).duplicate()) {
      if (!trace && seq != 0) record(t, seq, DuplicateNonce, h.ingress, 0, 0);
      return;
    }
    Header out;
    out.hashes = h.hashes;
    out.ingress = h.ingress;
    if (trace) {
      event(
          "ti",
          {{"g", seq}, {"ing", h.ingress}, {"peer", m_peers.at(h.ingress)}, {"rv_face", m_parent}});
      out.stage = Parent;
    } else {
      const auto* entry = m_enabled ? m_routes.table().findLongestPrefix(i.getName()) : nullptr;
      const auto decision=monotonicNs();
      const auto* route=entry ? m_routes.find(entry->getPrefix()) : nullptr;
      if (route && decision < route->deadlineNs) {
        // This workload installs one next hop per generation, as in the simulator.
        const auto& hop = entry->getNextHops().begin()->second;
        out.stage = Forward;
        out.port = hop.port;
        out.generation = route->generation;
        record(decision, seq, InterestRx, h.ingress, out.port, Temporary, out.generation);
      } else {
        out.stage = Lookup;
        out.installed = seq; // Echoed in the switch journal before table actions replace it.
        record(decision, seq, InterestRx, h.ingress, 0, Authority);
      }
    }
    m_link.send(out, &body);
  }

  void data(const ndn::Data& d, const ndn::Block& body, const Header& h, int64_t t)
  {
    const bool trace = d.getContentType()==ndn::tlv::ContentType_KiteAck;
    uint32_t seq = sequence(d.getName());
    ss::Lifetime lease = ss::Lifetime::zero();
    if (trace) {
      if (!isKiteName(d.getName()) || !ndn::security::verifySignature(d,*m_rvCert)) return;
      const ndn::kite::Ack ack(d);
      const auto& announcement=ack.getPrefixAnnouncement();
      if (!announcement || !announcement->getData() || announcement->getAnnouncedName()!=m_prefix ||
          !ndn::security::verifySignature(*announcement->getData(),*m_rvCert)) return;
      const auto remembered=m_pit.findByPrefix(d.getName());
      const auto match=std::find_if(remembered.begin(),remembered.end(),
          [&](const auto& interest) { return interest->getName()==d.getName(); });
      if (match==remembered.end()) return;
      const ndn::kite::Request request(**match);
      if (!request.canMatch(ack) || !request.getTimestamp() || !request.getExpiration() ||
          announcement->getExpiration()!=*request.getExpiration()) return;
      seq = wireGeneration(request.getTimestamp()->count(),m_origin);
      lease = ndn::time::duration_cast<ss::Lifetime>(announcement->getExpiration());
    }
    else {
      if (isKiteName(d.getName())) return;
      if (!ndn::security::verifyDigest(d,ndn::DigestAlgorithm::SHA256) &&
          !ndn::security::verifySignature(d,*m_producerCert)) return;
    }
    auto ports = trace ? m_pit.takeLiveTraceMatchPorts(d.getName()) : m_pit.takeDataMatchPorts(d.getName());
    if (ports.empty()) {
      if (!trace && seq != 0) record(t, seq, Unsolicited, h.ingress, 0, 0);
      return;
    }
    if (trace) {
      if (ports.size() != 1 || h.ingress != m_parent || lease <= ss::Lifetime::zero())
        throw std::runtime_error("unexpected trace path or lease");
      const auto port = *ports.begin();
      const int64_t until =
          monotonicNs() + ndn::time::duration_cast<ndn::time::nanoseconds>(lease).count();
      if (seq > m_floor && m_routes.learn(m_prefix, {seq, port, until},
                                          ss::TimePoint(ndn::time::nanoseconds(until)), true)) {
        m_deadline = until;
        event("local", {{"g", seq},
                        {"ing", h.ingress},
                        {"port", port},
                        {"peer", m_peers.at(port)},
                        {"deadline", until},
                        {"ttl", ndn::time::duration_cast<ndn::time::milliseconds>(lease).count()}});
        Header ctrl;
        ctrl.stage = Control;
        ctrl.hashes = nameHashes(m_prefix);
        ctrl.port = port;
        ctrl.generation = seq;
        ctrl.installed = m_hold;
        ctrl.deadline = until;
        m_link.send(ctrl, &m_prefix.wireEncode());
      }
    }
    for (auto port : ports) {
      if (!trace)
        record(t, seq, DataRx, h.ingress, port, Reverse);
      if (port == 0) {
        notify("branch_data", {{"seq", seq}, {"ing", h.ingress}, {"peer", m_peers.at(h.ingress)}});
      } else {
        Header out;
        out.hashes = h.hashes;
        out.stage = Forward;
        out.ingress = h.ingress;
        out.port = port;
        m_link.send(out, &body);
      }
    }
  }

  Ethernet m_link;
  int m_control;
  uint8_t m_parent;
  std::map<unsigned, std::string> m_peers;
  std::string m_role;
  std::ofstream m_events, m_packets;
  ss::PendingInterestTable m_pit;
  ss::PendingRoutes m_routes;
  const ndn::Name m_prefix{"/rv/alice/photo"}, m_workload{"/rv/alice/photo/data"};
  std::shared_ptr<ndn::security::v2::Certificate> m_rvCert, m_producerCert;
  uint64_t m_origin = 0;
  uint32_t m_trial = 0, m_floor = 0, m_hold = 0;
  int64_t m_deadline = 0;
  bool m_enabled = false;
};

} // namespace

int main(int argc, char** argv)
{
  try {
    if (argc < 7 || (argc - 5) % 2 != 0)
      throw std::invalid_argument(
          "usage: module NODE CONTROL_FD LOG_DIR PARENT_PORT [PORT PEER]...");
    std::map<unsigned, std::string> peers;
    for (int i = 5; i < argc; i += 2) {
      auto port = std::stoul(argv[i]);
      if (port > 255 || !peers.emplace(port, argv[i + 1]).second)
        throw std::invalid_argument("port map");
    }
    Module module(std::stoul(argv[1]), std::stoi(argv[2]), argv[3], std::stoul(argv[4]),
                  std::move(peers));
    module.run();
    return 0;
  } catch (const std::exception& error) {
    std::cerr << "statim-pof-module: " << error.what() << '\n';
    return 1;
  }
}
