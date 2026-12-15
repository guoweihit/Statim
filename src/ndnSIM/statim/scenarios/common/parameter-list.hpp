// SPDX-License-Identifier: GPL-3.0-or-later
#ifndef STATIM_PARAMETER_LIST_HPP
#define STATIM_PARAMETER_LIST_HPP

#include <cmath>
#include <cstddef>
#include <sstream>
#include <stdexcept>
#include <string>
#include <vector>

namespace ns3 {
namespace scenario {

// Accept one value for all positions or a comma-separated value for each.
inline std::vector<double>
PerPosition(const std::string& text, std::size_t count, double fallback)
{
  if (text.empty())
    return std::vector<double>(count, fallback);
  std::istringstream input(text);
  std::vector<double> values;
  for (std::string part; std::getline(input, part, ',');) {
    std::size_t used = 0;
    double value = std::stod(part, &used);
    if (used != part.size() || !std::isfinite(value) || value < 0 || value * 1e6 >= std::ldexp(1.0, 63))
      throw std::invalid_argument("Invalid nonnegative value in " + text);
    values.push_back(value);
  }
  if (text.back() == ',' || (values.size() != 1 && values.size() != count))
    throw std::invalid_argument("Expected one value or one per position in " + text);
  if (values.size() == 1)
    return std::vector<double>(count, values.front());
  return values;
}

} // namespace scenario
} // namespace ns3
#endif
