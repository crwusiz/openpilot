from dataclasses import dataclass, field

from opendbc.car.can_definitions import CanData


# Hyundai navigation status, ADASIS route data, and adjacent observed frames.
NAVI_CAN_ADDRESSES = frozenset({
  0x093, 0x094, 0x098, 0x099, 0x09A, 0x1FA, 0x364, 0x380,
  0x4A3, 0x4AD, 0x4B0, 0x4B4, 0x4B8, 0x4B9, 0x4BA, 0x4BE, 0x4BF, 0x4C1, 0x4DE,
})
REPORT_INTERVAL_NS = 5_000_000_000


@dataclass
class FrameStats:
  last_ns: int
  last_data: bytes
  count: int = 0
  payload_changes: int = 0
  max_gap_ns: int = 0
  route_states: set[int] = field(default_factory=set)
  profiles: set[tuple[int, int]] = field(default_factory=set)


class NaviCanDiagnostics:
  def __init__(self):
    self.frames: dict[tuple[str, int, int], FrameStats] = {}
    self.report_ns = None

  def observe(self, frames: list[CanData], now_ns: int, *, outgoing: bool = False):
    for address, data, src in frames:
      if address not in NAVI_CAN_ADDRESSES:
        continue
      if outgoing:
        source, bus = 'tx', src
      elif src >= 0xC0:
        source, bus = 'rejected', src - 0xC0
      elif src >= 0x80:
        source, bus = 'returned', src - 0x80
      else:
        source, bus = 'rx', src

      key = (source, bus, address)
      stats = self.frames.get(key)
      if stats is None:
        stats = self.frames[key] = FrameStats(now_ns, data)
      stats.count += 1
      stats.payload_changes += data != stats.last_data
      stats.max_gap_ns = max(stats.max_gap_ns, now_ns - stats.last_ns)
      stats.last_ns = now_ns
      stats.last_data = data

      if address == 0x4B9 and len(data) == 8:
        stats.route_states.add(data[2] >> 6)
      elif address in (0x4BA, 0x4B0, 0x094, 0x098):
        start = 8 if address in (0x094, 0x098) else 0
        if len(data) >= start + 8:
          path_index = ((data[start + 1] >> 5) | (data[start + 2] << 3)) & 0x3F
          profile_type = ((data[start + 6] >> 5) | (data[start + 7] << 3)) & 0x1F
          stats.profiles.add((path_index, profile_type))

    if self.frames and self.report_ns is None:
      self.report_ns = now_ns

  def report(self, now_ns: int) -> dict | None:
    if self.report_ns is None or now_ns - self.report_ns < REPORT_INTERVAL_NS:
      return None

    summary = {}
    expired = []
    for (source, bus, address), stats in sorted(self.frames.items()):
      key = f'{source}{bus}:{address:03x}'
      age_ns = max(0, now_ns - stats.last_ns)
      frame = {
        'count': stats.count,
        'payload_changes': stats.payload_changes,
        'age_ms': age_ns // 1_000_000,
        'max_gap_ms': max(age_ns, stats.max_gap_ns) // 1_000_000,
      }
      if stats.route_states:
        frame['route_states'] = sorted(stats.route_states)
      if stats.profiles:
        frame['path_profile'] = sorted(stats.profiles)
      summary[key] = frame

      if stats.count:
        stats.count = stats.payload_changes = stats.max_gap_ns = 0
        stats.route_states.clear()
        stats.profiles.clear()
      else:
        expired.append((source, bus, address))

    for key in expired:
      del self.frames[key]
    self.report_ns = now_ns if self.frames else None
    return summary
