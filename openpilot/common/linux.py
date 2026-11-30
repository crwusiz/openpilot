class LinuxSystemStats:
  def __init__(self) -> None:
    self._last_cpu_times = self._read_cpu_times()

  @staticmethod
  def _read_cpu_times() -> dict[int, tuple[int, int]]:
    cpu_times = {}
    with open('/proc/stat') as f:
      for line in f:
        if not line.startswith('cpu'):
          break
        name, *values = line.split()
        if not name[3:].isdigit():
          continue

        times = [int(value) for value in values]
        idle = sum(times[3:5])
        total = sum(times[:8])
        cpu_times[int(name[3:])] = (idle, total)
    return cpu_times

  def cpu_usage_percent_by_core(self) -> dict[int, float]:
    current_cpu_times = self._read_cpu_times()
    usage = {}
    for cpu, (idle, total) in sorted(current_cpu_times.items()):
      last_idle, last_total = self._last_cpu_times.get(cpu, (idle, total))
      idle_delta = idle - last_idle
      total_delta = total - last_total
      if idle_delta < 0 or total_delta <= 0:
        usage[cpu] = 0.
      else:
        usage[cpu] = max(0., min(100., 100. * (total_delta - idle_delta) / total_delta))

    self._last_cpu_times = current_cpu_times
    return usage

  @staticmethod
  def memory_usage_percent() -> float:
    memory = {}
    with open('/proc/meminfo') as f:
      for line in f:
        key, value, *_ = line.split()
        if key in ('MemTotal:', 'MemAvailable:'):
          memory[key] = int(value)

    total = memory['MemTotal:']
    return max(0., min(100., 100. * (total - memory['MemAvailable:']) / total))
