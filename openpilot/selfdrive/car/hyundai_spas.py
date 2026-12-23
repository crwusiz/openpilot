"""Route confirmed CAN-FD lane-change indications through an APRK session."""

from math import inf, isfinite

from opendbc.car import structs
from opendbc.car.hyundai.hyundaicanfd import BlinkerHold, CanBus
from opendbc.car.hyundai.spas import STALK, Session, stalk_pressed
from opendbc.car.hyundai.values import HyundaiFlags, HyundaiSafetyFlags
from openpilot.cereal import log

LANE_CHANGING = (log.LaneChangeState.laneChangeStarting, log.LaneChangeState.laneChangeFinishing)
STALK_TIMEOUT = 0.5


class SpasSignals:
  def __init__(self, cp, replay=False):
    self.session = None
    if (not replay and not cp.passive and cp.brand == "hyundai" and
        cp.flags & HyundaiFlags.CANFD_SPAS_BLINKERS and not cp.flags & HyundaiFlags.CANFD_ENABLE_BLINKERS):
      bus = CanBus(cp).ECAN
      self.panda_index, self.panda_bus = divmod(bus, 4)
      if self.panda_index < len(cp.safetyConfigs):
        config = cp.safetyConfigs[self.panda_index]
        if (config.safetyModel == structs.CarParams.SafetyModel.hyundaiCanfd and
            config.safetyParam & HyundaiSafetyFlags.CANFD_SPAS_BLINKERS):
          self.safety_param = config.safetyParam
          self.session = Session(bus)

    self.stalk_time = -inf
    self.stalk_frames = 0
    self.stalk_active = False
    self.driver_override = False
    self.blinker_hold = BlinkerHold()
    self.tx_blocked = None

  @property
  def owns_blinker(self):
    return self.session is not None and self.session.state not in ("idle", "failed")

  def observe(self, can_list, now, can_clock_nanos):
    session = self.session
    if session is None:
      return
    for stamp, packets in can_list:
      age = (can_clock_nanos - stamp) * 1e-9
      if not 0 <= age < 0.1:
        continue
      received = now - age
      for address, data, bus in packets:
        if bus != session.bus:
          continue
        session.observe(address, bus, data, received)
        if address == STALK:
          pressed = stalk_pressed(data)
          if pressed is None:
            self.stalk_frames = 0
            self.driver_override = True
          else:
            consecutive = 0 <= received - self.stalk_time < STALK_TIMEOUT
            self.stalk_frames = min(3, self.stalk_frames + 1) if consecutive else 1
            self.stalk_time = received
            self.stalk_active = pressed
            self.driver_override |= pressed

  def _panda_ready(self, sm):
    pandas = sm["pandaStates"]
    if len(pandas) <= self.panda_index:
      return False
    panda = pandas[self.panda_index]
    can = getattr(panda, f"canState{self.panda_bus}")
    tx_rejected = self.owns_blinker and self.tx_blocked is not None and panda.safetyTxBlocked != self.tx_blocked
    self.tx_blocked = panda.safetyTxBlocked
    return (panda.safetyModel == structs.CarParams.SafetyModel.hyundaiCanfd and
            panda.safetyParam == self.safety_param and panda.controlsAllowed and
            not (tx_rejected or can.busOff or can.errorWarning or can.errorPassive))

  def update(self, cs, sm, now, initialized, *, atc_allowed):
    session = self.session
    if session is None:
      return []

    cc, model = sm["carControl"], sm["modelV2"]
    desire = 0
    # An ATC frame vetoed by a live toggle must never become a manual lane change.
    atc = model.meta.atcDirection != log.LaneChangeDirection.none
    if not atc and cc.latActive and not cc.cruiseControl.cancel and model.meta.laneChangeState in LANE_CHANGING:
      if cc.leftBlinker != cc.rightBlinker:
        requested = 3 if cc.leftBlinker else 4
        if model.meta.desire.raw == requested:
          desire = requested
    hold = self.blinker_hold.update(model, desire)
    direction = {0: None, 3: "left", 4: "right"}[hold]
    if (atc and atc_allowed and model.meta.navModel and model.meta.navMapValid and cc.enabled and cc.latActive and not cc.cruiseControl.cancel
        and cc.leftBlinker != cc.rightBlinker and not (cs.steeringPressed or cs.brakePressed or cs.gasPressed)
        and 0 <= now - sm.recv_time["modelV2"] < .1 and 0 <= now - sm.recv_time["carControl"] < .1):
      left = model.meta.atcDirection == log.LaneChangeDirection.left
      opposite = cs.rightBlinker if left else cs.leftBlinker
      if (not cs.canTimeout and not opposite and cs.blinkerLamp in (0, 1 if left else 2)
          and cc.leftBlinker == left and model.meta.navCommand in ((15,) if left else (10, 20, 23))):
        direction = "left" if left else "right"

    if direction is None and session.state == "idle" and not self.stalk_active:
      self.driver_override = False
    override = self.driver_override or (cs.leftBlinker and cs.rightBlinker)
    healthy = (initialized and cs.canValid and isfinite(cs.vEgo) and cs.gearShifter == structs.CarState.GearShifter.drive and
               self.stalk_frames >= 3 and 0 <= now - self.stalk_time < STALK_TIMEOUT and
               sm.all_checks(["carControl", "modelV2", "pandaStates"]) and
               all(0 <= now - sm.recv_time[service] < 0.35 for service in ("carControl", "modelV2", "pandaStates")) and
               self._panda_ready(sm))
    request = f"atc-{direction}" if atc and direction else direction
    return session.update(now, healthy=healthy, request=request, direction=direction, driver_override=override)
