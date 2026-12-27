from dataclasses import dataclass, field

from opendbc.car.can_definitions import CanData


# Hyundai navigation status, ADASIS route data, and adjacent observed frames.
@dataclass(frozen=True, slots=True)
class NaviCanConfig:
  addresses: frozenset[int] = frozenset({
    0x093, 0x094, 0x098, 0x099, 0x09A, 0x161, 0x162, 0x1FA, 0x364, 0x380,
    0x4A3, 0x4AD, 0x4B0, 0x4B4, 0x4B8, 0x4B9, 0x4BA, 0x4BE, 0x4BF, 0x4C1, 0x4DE,
  })
  display_addresses: tuple[int, ...] = (0x161, 0x162)
  report_interval_ns: int = 5_000_000_000
  max_alert_edges: int = 12
  ccnc_fault_names: tuple[str, ...] = ('FSS', 'FCA', 'LSS', 'SLA', 'DAW', 'HBA', 'SCC', 'LFA', 'HDA', 'LCA', 'HDP', 'DAS', 'ESS')


NAVI_CAN = NaviCanConfig()


@dataclass
class DisplayFrameStats:
  counter: int | None = None
  hdp: int | None = None
  icons: tuple[int, int] | None = None
  repeats: int = 0
  jumps: int = 0
  hdp_changes: int = 0
  icon_changes: int = 0
  faults: dict[str, set[int]] = field(default_factory=dict)
  hands_warnings: set[tuple[int, int, int]] = field(default_factory=set)
  active_alert: int = 0
  alert_edges: list[tuple[int, int]] = field(default_factory=list)
  missed_edges: int = 0

  def _alert(self, stamp_ns: int, value: int):
    if value == self.active_alert:
      return
    self.active_alert = value
    if len(self.alert_edges) == NAVI_CAN.max_alert_edges:
      # Preserve the first transition and the latest state even if the input flaps.
      self.alert_edges.pop()
      self.missed_edges += 1
    self.alert_edges.append((stamp_ns, value))

  def observe(self, address: int, data: bytes, stamp_ns: int):
    counter = data[2]
    if self.counter is not None:
      delta = (counter - self.counter) % 256
      self.repeats += delta == 0
      self.jumps += delta > 1
    self.counter = counter
    if address == 0x161:
      icons = ((data[26] >> 4) & 7, data[28] & 7)
      self.icon_changes += self.icons is not None and icons != self.icons
      self.icons = icons
      alert2 = ((data[16] >> 6) | (data[17] << 2)) & 31
      alert3 = data[17] >> 3
      if alert2 in (1, 2) or alert3 == 26:
        self.hands_warnings.add((alert2, alert3, data[20] >> 4))
        self._alert(stamp_ns, alert2 | (alert3 << 5))
      else:
        self._alert(stamp_ns, 0)
      return

    hdp = (data[23] >> 4) & 1
    self.hdp_changes += self.hdp is not None and hdp != self.hdp
    self.hdp = hdp
    # Thirteen adjacent three-bit fault fields start at bit 213.
    faults = (int.from_bytes(data[26:], 'little') >> 5) & ((1 << (3 * len(NAVI_CAN.ccnc_fault_names))) - 1)
    self._alert(stamp_ns, faults)
    if faults:
      for idx, name in enumerate(NAVI_CAN.ccnc_fault_names):
        value = (faults >> (3 * idx)) & 7
        if value:
          self.faults.setdefault(name, set()).add(value)

  def report(self, clock: str):
    summary = {'counter': self.counter, 'counter_repeats': self.repeats, 'counter_jumps': self.jumps}
    if self.icons is not None:
      summary.update(hda_icon=self.icons[0], lfa_icon=self.icons[1], icon_changes=self.icon_changes,
                     hands_warnings=[{'alert2': a, 'alert3': b, 'sound2': s} for a, b, s in sorted(self.hands_warnings)])
    else:
      summary.update(hdp=self.hdp, hdp_changes=self.hdp_changes, faults={k: sorted(v) for k, v in self.faults.items()})
    if self.alert_edges:
      # Decode only the transitions, outside the per-frame CAN processing path.
      edges = []
      for stamp, value in self.alert_edges:
        if self.icons is not None:
          state = {'alert2': value & 31, 'alert3': value >> 5}
        else:
          state = {name: code for i, name in enumerate(NAVI_CAN.ccnc_fault_names) if (code := (value >> (3 * i)) & 7)}
        edges.append({clock: stamp, 'state': state})
      summary.update(alert_edges=edges, missed_edges=self.missed_edges)
      self.alert_edges.clear()
      self.missed_edges = 0
    self.repeats = self.jumps = self.hdp_changes = self.icon_changes = 0
    self.faults.clear()
    self.hands_warnings.clear()
    return summary


@dataclass
class FrameStats:
  last_ns: int
  last_data: bytes
  count: int = 0
  payload_changes: int = 0
  max_gap_ns: int = 0
  route_states: set[int] = field(default_factory=set)
  profiles: set[tuple[int, int]] = field(default_factory=set)
  display: DisplayFrameStats | None = None


class NaviCanDiagnostics:
  def __init__(self):
    self.frames: dict[tuple[str, int, int], FrameStats] = {}
    self.report_ns = None

  def observe(self, frames: list[CanData], now_ns: int, *, outgoing: bool = False, can_boot_ns: int | None = None):
    addresses = NAVI_CAN.addresses
    for address, data, src in frames:
      if address not in addresses:
        continue
      is_display = address in NAVI_CAN.display_addresses
      if is_display and len(data) != 32:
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

      if is_display:
        if stats.display is None:
          stats.display = DisplayFrameStats()
        stats.display.observe(address, data, now_ns if can_boot_ns is None else can_boot_ns)
      elif address == 0x4B9 and len(data) == 8:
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
    if self.report_ns is None or now_ns - self.report_ns < NAVI_CAN.report_interval_ns:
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
      if stats.display is not None and stats.count:
        frame.update(stats.display.report('mono_ns' if source == 'tx' else 'can_boot_ns'))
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
