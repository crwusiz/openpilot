"""Rate-limited ATC diagnostics from the controller and the actual modelV2 output."""
from dataclasses import dataclass

from openpilot.selfdrive.navigation.tbt import TBT, guidance_age, tbt_maneuver, tbt_route_id


@dataclass(frozen=True, slots=True)
class StatusConfig:
  sample_ns: int = 1_000_000_000
  heartbeat_ns: int = 30_000_000_000
  switches: tuple[str, ...] = ("NavigationEnabled", "NavModelEnabled", "AutoTurnControl")


STATUS = StatusConfig()


def _phone_status(sm, now_ns):
  tbt = sm["naviTbt"]
  if not tbt.connected or not tbt.active:
    return "inactive"
  if not sm.valid["naviTbt"] or guidance_age(tbt, sm.logMonoTime["naviTbt"], now_ns) >= TBT.max_age_s:
    return "stale"
  if not sm.valid["navInstruction"] or sm["navInstruction"].routeId != tbt_route_id(tbt):
    return "route_mismatch"
  if tbt.distance <= 0 or (tbt.destinationDistance >= 0 and tbt.destinationDistance < tbt.distance):
    return "invalid_distance"
  if tbt.unprotectedLeft or (tbt.naviType == 1 and tbt.turnType == 1008):
    return "unprotected"
  return "supported" if tbt_maneuver(tbt) is not None else "unsupported"


class AtcStatus:
  def __init__(self, params, publish, model_state: str):
    self.params = params
    self.publish = publish
    self.model_state = model_state
    # Read the boot result once. The live prep state changes to "ready" after warmup.
    self.prep_info = {}
    try:
      info = params.get("NavModelPrepInfo")
    except Exception:
      # A missing optional diagnostic key must never prevent modeld startup.
      info = None
    if isinstance(info, dict):
      self.prep_info = {k: info[k] for k in ("prep_source", "prep_error", "prep_code", "prep_retry") if k in info}
    self.next_sample = self.next_report = 0
    self.previous = None
    self.request = (0, 0, False, 0, False, False, 0)

  def update(self, now_ns, nav, sm, meta, valid):
    # Capture even a one-frame request or cancellation. A manual desire has no ATC direction.
    direction = meta.atcDirection.raw
    atc = nav.atc if nav else None
    block = sm["atcSensors"].signalBlock if atc is not None else None
    # A later junction may be eligible for less than one second while a prior fault persists.
    blocked = atc is not None and atc.status.startswith("spas_")
    signal_active = atc is not None and sm["atcSensors"].signalActive
    # Capture the first observed lamp edge, even if it falls between periodic reports.
    lamp = sm["carState"].blinkerLamp if atc is not None and (direction or signal_active) else 0
    request = (direction, meta.desire.raw if direction else 0, meta.atcTurnSpeed > 0., block.raw if block is not None else 0,
               blocked, signal_active, lamp)
    if now_ns < self.next_sample and request == self.request:
      return
    self.next_sample = now_ns + STATUS.sample_ns
    ended = bool(self.request[0] and not direction)
    self.request = request
    navigation, noo, enabled = (self.params.get_bool(k) for k in STATUS.switches)
    if not (navigation and noo and enabled):
      state = "disabled"
    elif nav is None:
      state = "no_model"
    elif atc is None:
      state = "unsupported"
    elif nav.wait_for_gps:
      state = "wait_receiver_gps"
    elif atc.canceled:
      state = "canceled"
    elif nav.cue is None:
      state = "no_guidance"
    elif not meta.navMapValid:
      state = "no_map"
    else:
      state = atc.status

    fields = {
      **self.prep_info,
      "state": state, "navigation": navigation, "noo": noo, "requested": enabled,
      "model": self.model_state, "prep": self.params.get("NavModelPrepState") or "unknown",
      "available": atc is not None, "armed": bool(nav and nav.atc_enabled), "active": bool(valid and direction), "valid": valid,
      "map": meta.navMapValid, "command": meta.navCommand, "direction": direction, "desire": request[1],
      "lat_active": sm["carControl"].latActive, "ended": ended,
    }
    if nav is not None:
      # Explain no_guidance without recording road names, coordinates or a changing distance.
      fields["tbt"] = _phone_status(sm, now_ns)
      phone = sm["naviTbt"]
      if phone.connected and phone.active and phone.naviType in (0, 1) and 0 < phone.turnType <= 255:
        fields.update(tbt_source=phone.naviType, tbt_turn=phone.turnType)
    if atc is not None:
      sensors = sm["atcSensors"]
      if ended and atc.override_inputs is not None:
        fields.update(atc.override_inputs)
      if block is not None and block.raw:
        fields["signal_block"] = str(block)
      fields.update(reason=state if state == "wait_receiver_gps" else atc.status, rear=sensors.rearValid, signals=sensors.signalsValid,
                    signal_active=signal_active, signal_sync=sensors.signalSync, lamp=sm["carState"].blinkerLamp,
                    turn_limit_kph=round(meta.atcTurnSpeed * 3.6))
    if fields != self.previous or now_ns >= self.next_report:
      self.previous = fields
      self.next_report = now_ns + STATUS.heartbeat_ns
      self.publish("modeld.atc_status", **fields)
