"""Add endpoint observations and a graceful final-Interest signal for unbounded trains."""
from pathlib import Path

def insert(file, before, code):
    text = file.read_text()
    if text.count(before) != 1:
        raise ValueError("unexpected upstream source at " + before)
    file.write_text(text.replace(before, code + before))

client = Path("src/ndn-traffic-client.cpp")
server = Path("src/ndn-traffic-server.cpp")
for source in (client, server):
    insert(source, "namespace ndn {", '#include "traffic-observer.hpp"\n\n')
insert(client, "    m_signalSet.async_wait(", """    // Keep the same client and face across reattachment. Its final Interest
    // takes the ordinary count-limited Data, Nack or timeout completion path.
    boost::asio::signal_set finishTrain(m_ioService);
    if (!m_nMaximumInterests) {
      finishTrain.add(SIGUSR1);
      finishTrain.async_wait([this] (const boost::system::error_code& error, int) {
        if (!error)
          setMaximumInterests(m_nInterestsSent + 1);
      });
    }
""")
insert(client, "          m_face.expressInterest(interest,", "          observeTraffic('I', interest.getName());\n")
insert(client, '    auto logLine = "Data Received', "    observeTraffic('D', data.getName(), &data);\n")
head = "  onInterest(const Interest& interest, std::size_t patternId)\n  {\n"
text = server.read_text()
if text.count(head) != 1:
    raise ValueError("unexpected upstream producer callback")
server.write_text(text.replace(head, head + "    observeTraffic('P', interest.getName());\n"))
