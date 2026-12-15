// Measurement-only callbacks compiled into the pinned NDN Traffic Generator.
#pragma once
#include <fstream>
#include <cstdlib>
#include <time.h>
#include <ndn-cxx/data.hpp>
#include <ndn-cxx/security/verification-helpers.hpp>

inline void observeTraffic(char event, const ndn::Name& name, const ndn::Data* data=nullptr)
{
  timespec ts{};
  if (clock_gettime(CLOCK_MONOTONIC,&ts)!=0) throw std::runtime_error("CLOCK_MONOTONIC");
  const char* path=std::getenv("STATIM_APP_LOG");
  if (!path) return;
  static std::ofstream log(path,std::ios::app);
  if (!log) throw std::runtime_error("cannot open application event log");
  if (data && (data->getName()!=name || data->getContent().value_size()!=1024 ||
      !ndn::security::verifyDigest(*data,ndn::DigestAlgorithm::SHA256)))
    throw std::runtime_error("invalid application Data");
  log << (static_cast<int64_t>(ts.tv_sec)*1000000000+ts.tv_nsec) << '\t' << event
      << '\t' << name.toUri() << std::endl;
}
