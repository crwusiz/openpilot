"""Rate-limited ATC diagnostics from the controller and the actual modelV2 output."""
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class StatusConfig:
  sample_ns: int = 1_000_000_000
  heartbeat_ns: int = 30_000_000_000
  switches: tuple[str, ...] = ("NavigationEnabled", "NavModelEnabled", "AutoTurnControl")


STATUS = StatusConfig()


class AtcStatus:
  def __init__(self, params, publish, model_state: str):
    self.params = params
    self.publish = publish
    self.model_state = model_state
    self.next_sample = self.next_report = 0
    self.previous = None
    self.request = (0, 0)

  def update(self, now_ns, nav, sm, meta, valid):
    # Capture even a one-frame request or cancellation. A manual desire has no ATC direction.
    direction = meta.atcDirection.raw
    request = direction, meta.desire.raw if direction else 0
    if now_ns < self.next_sample and request == self.request:
      return
    self.next_sample = now_ns + STATUS.sample_ns
    ended = bool(self.request[0] and not direction)
    self.request = request
    navigation, noo, enabled = (self.params.get_bool(k) for k in STATUS.switches)
    atc = nav.atc if nav else None
    if not (navigation and noo and enabled):
      state = "disabled"
    elif nav is None:
      state = "no_model"
    elif atc is None:
      state = "unsupported"
    elif atc.canceled:
      state = "canceled"
    elif nav.cue is None:
      state = "no_guidance"
    elif not meta.navMapValid:
      state = "no_map"
    else:
      state = atc.status

    fields = {
      "state": state, "navigation": navigation, "noo": noo, "requested": enabled,
      "model": self.model_state, "prep": self.params.get("NavModelPrepState") or "unknown",
      "available": atc is not None, "armed": bool(nav and nav.atc_enabled), "active": bool(valid and direction), "valid": valid,
      "map": meta.navMapValid, "command": meta.navCommand, "direction": direction, "desire": request[1],
      "lat_active": sm["carControl"].latActive, "ended": ended,
    }
    if atc is not None:
      sensors = sm["atcSensors"]
      fields.update(reason=atc.status, rear=sensors.rearValid, signals=sensors.signalsValid,
                    signal_active=sensors.signalActive, lamp=sm["carState"].blinkerLamp)
    if fields != self.previous or now_ns >= self.next_report:
      self.previous = fields
      self.next_report = now_ns + STATUS.heartbeat_ns
      self.publish("modeld.atc_status", **fields)
