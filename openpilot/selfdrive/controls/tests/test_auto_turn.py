import pytest

from openpilot.cereal import log
from openpilot.selfdrive.controls.lib.auto_turn import AutoTurn, Desire, Direction, TURN, turn_speed_limit
from openpilot.selfdrive.navigation.model_input import Guidance


class Approach(dict):
  def __init__(self, command=20):
    super().__init__((key, log.Event.new_message().init(key)) for key in ('carState', 'carControl', 'atcSensors', 'radarState'))
    self.valid = dict.fromkeys(self, True)
    self.now = 100_000_000_000
    self.command = command
    self.atc = AutoTurn()
    self.turn = command in (10, 15)
    self.cs = self['carState']
    self.cs.gearShifter = 'drive'
    self.cs.canValid = True
    self.cs.vEgo = 5. if self.turn else 20.
    self.cs.rightLaneLine = 10
    self['carControl'].latActive = self['carControl'].enabled = True
    self.sensors = self['atcSensors']
    self.sensors.laneValid = self.sensors.signalsValid = self.sensors.rearValid = True
    self.model = log.ModelDataV2.new_message()
    self.model.roadEdges = [{'x': [0., 10.], 'y': [y, y]} for y in (-2., 2.)]
    self.model.roadEdgeStds = [.2, .2]
    self.model.laneLineProbs = [.1, .9, .9, .1]
    self.model.meta.laneChangeAvailableRight = True
    self.model.meta.desireState = [0., 0., 0., 0., .9, 0., 0., 0.]
    self.distance = 30. if self.turn else 190.
    self.tail = 1500
    self.route = 1

  def step(self, frames=1, *, move=True, map_ok=True, stale='', fix=None, enabled=True, lane_stamp=None):
    for _ in range(frames):
      self.now += 50_000_000
      if move:
        self.distance -= .05 * self.cs.vEgo
      self.logMonoTime = dict.fromkeys(self, self.now)
      self.sensors.laneMonoTime = self.now if lane_stamp is None else lane_stamp
      if stale:
        self.logMonoTime[stale] -= 200_000_000
      cue = Guidance(self.route, self.command, self.distance, self.tail, fix or self.now)
      self.atc.update(self, cue if map_ok else None, self.model, self.now, 50 / 3.6, enabled=enabled)
    return self.atc.desire

  def signal(self):
    assert self.step(17) == Desire.none
    assert self.atc.direction == (Direction.left if self.command == 15 else Direction.right)
    self.sensors.signalActive = True
    self.cs.blinkerLamp = self.atc.direction
    self.cs.leftBlinker = self.atc.direction == Direction.left
    self.cs.rightBlinker = not self.cs.leftBlinker


def test_turn_approach_profile_in_physical_units():
  for invalid in (0., -1., float('nan'), float('inf')):
    assert turn_speed_limit(invalid) == 0.
  for speed in (20., 35., 40., 50., 60., 80.):
    distance = 8. * (20. / 3.6) + ((speed / 3.6)**2 - (20. / 3.6)**2) / (2. * 1.2)
    assert turn_speed_limit(distance) * 3.6 == pytest.approx(speed)
  assert turn_speed_limit(10.) * 3.6 == pytest.approx(20.)
  assert turn_speed_limit(110., 10.) == turn_speed_limit(100.)
  assert turn_speed_limit(3., 10.) == TURN.target_speed_mps
  assert not turn_speed_limit(100., float('nan'))


@pytest.mark.parametrize('command', [10, 15])
def test_preview_precedes_speed_and_signal_gates(command):
  a = Approach(command)
  a['carControl'].longActive = True
  a.cs.vEgo, a.cs.vCruise, a.distance = 50 / 3.6, 60., 100.
  a.step(5, fix=a.now)
  assert not a.atc.turn_speed
  a.step(6)
  assert TURN.max_speed_mps < a.atc.turn_speed < a.cs.vEgo
  assert not a.atc.owns_signal and not a.atc.desire
  while a.distance > 40.:
    a.step()
  assert a.atc.turn_speed == TURN.target_speed_mps
  assert not a.atc.direction and not a.atc.desire
  a.cs.vEgo = 30 / 3.6
  a.step(6)
  assert a.atc.direction and not a.atc.desire and a.atc.turn_speed == TURN.target_speed_mps
  a.step(55)
  assert a.atc.canceled and a.atc.used
  assert not a.atc.turn_speed and not a.atc.direction and not a.atc.desire


@pytest.mark.parametrize('reason', ['map', 'stale', 'disabled', 'long', 'brake', 'gas', 'cancel', 'steer', 'blindspot', 'route', 'fault'])
def test_turn_preview_withdrawal(reason):
  a = Approach(15)
  a['carControl'].longActive = True
  a.cs.vEgo, a.cs.vCruise, a.distance = 15., 60., 100.
  a.step(6)
  assert a.atc.turn_speed > 0.
  if reason == 'long':
    a['carControl'].longActive = False
  elif reason == 'cancel':
    a.sensors.cancelButtonCount += 1
  elif reason == 'route':
    a.route += 1
  elif reason == 'fault':
    a.cs.accFaulted = True
  elif reason == 'blindspot':
    a.cs.leftBlindspot = True
  elif reason in ('brake', 'gas', 'steer'):
    setattr(a.cs, {'brake': 'brakePressed', 'gas': 'gasPressed', 'steer': 'steeringPressed'}[reason], True)
  a.step(map_ok=reason != 'map', stale='radarState' if reason == 'stale' else '', enabled=reason != 'disabled')
  assert not a.atc.turn_speed and not a.atc.direction
  if reason == 'cancel':
    a.step(6)
    assert a.atc.used and not a.atc.turn_speed


@pytest.mark.parametrize('command', [0, 20, 23])
def test_no_turn_speed_for_other_maneuvers(command):
  a = Approach(command)
  a['carControl'].longActive = True
  a.cs.vCruise = 100.
  a.step(10)
  assert not a.atc.turn_speed


@pytest.mark.parametrize('command,desire', [(10, Desire.turnRight), (15, Desire.turnLeft), (20, Desire.laneChangeRight),
                                            (23, Desire.laneChangeRight)])
def test_signal_then_execute_once_per_junction(command, desire):
  a = Approach(command)
  a.signal()
  assert a.step(19) == Desire.none
  assert a.step(6) == desire
  a.cs.steeringPressed = True
  a.cs.steeringTorque = -2 if command == 15 else 2
  assert a.step() == Desire.none and not a.atc.direction
  assert a.atc.owns_signal and a.atc.suppress_guidance(Guidance(a.route, command, a.distance, a.tail, a.now))
  a.cs.steeringPressed = a.cs.leftBlinker = a.cs.rightBlinker = a.sensors.signalActive = False
  a.cs.blinkerLamp = 0
  assert a.step(20) == Desire.none and not a.atc.direction
  assert not a.atc.owns_signal
  a.route += 1
  assert a.step(20) == Desire.none and not a.atc.direction
  a.tail -= 150
  a.distance = 30. if a.turn else 190.
  a.signal()
  assert a.step(25) == desire


def test_disable_drops_pending_approach_and_requires_new_fixes():
  a = Approach()
  a.step(5)
  assert a.atc.approaching and not a.atc.direction
  a.step(enabled=False)
  assert not a.atc.approaching and a.atc.point is None and not a.atc.clear_since
  assert not a.step(10, move=False, fix=a.now) and not a.atc.direction
  a.signal()


@pytest.mark.parametrize('command', [10, 15, 20, 23])
def test_disable_does_not_rearm_used_junction(command):
  a = Approach(command)
  a.signal()
  assert a.step(25) != Desire.none
  a.step(enabled=False)
  a.cs.leftBlinker = a.cs.rightBlinker = a.sensors.signalActive = False
  a.cs.blinkerLamp = 0
  assert not a.atc.direction and a.atc.owns_signal
  assert a.step(24) == Desire.none and not a.atc.direction
  assert not a.atc.owns_signal
  a.tail -= 150
  a.distance = 30. if a.turn else 190.
  a.signal()


def test_driver_stalk_releases_lamp_guard_with_atc_off():
  a = Approach()
  a.signal()
  a.step(enabled=False)
  assert a.atc.owns_signal
  a.cs.rightBlinkerStalkCount += 1
  a.step(enabled=False)
  assert not a.atc.owns_signal and not a.atc.direction


@pytest.mark.parametrize('reason', ['brake', 'gas', 'cancel', 'can', 'opposite', 'stalk', 'manual', 'rear', 'front', 'bsd',
                                    'unknown', 'solid', 'hazards', 'steer', 'gear', 'speed', 'radar', 'signals'])
def test_blocked_admission(reason):
  a = Approach()
  cs, sensors = a.cs, a.sensors
  match reason:
    case 'brake':
      cs.brakePressed = True
    case 'gas':
      cs.gasPressed = True
    case 'cancel':
      a['carControl'].cruiseControl.cancel = True
    case 'can':
      cs.canValid = False
    case 'opposite':
      cs.leftBlinker = True
    case 'stalk':
      cs.blinkerLever = 1
    case 'manual':
      a.model.meta.laneChangeState = 'preLaneChange'
    case 'rear':
      sensors.rightBlocked = True
    case 'front':
      lead = a['radarState'].leadRight
      lead.present, lead.dRel, lead.vRel = True, 12., -8.
    case 'bsd':
      cs.rightBlindspot = True
    case 'unknown':
      sensors.laneValid = False
    case 'solid':
      cs.rightLaneLine = 11
    case 'hazards':
      cs.blinkerLamp = 3
    case 'steer':
      cs.steerFaultPermanent = True
    case 'gear':
      cs.gearShifter = 'reverse'
    case 'speed':
      cs.vEgo = 13.
    case 'radar':
      a['radarState'].radarErrors.radarFault = True
    case 'signals':
      sensors.signalsValid = False
  assert a.step(30) == Desire.none and not a.atc.direction


@pytest.mark.parametrize('service', ['carState', 'carControl', 'atcSensors', 'radarState'])
def test_sensor_loss_during_maneuver(service):
  a = Approach()
  a.signal()
  assert a.step(25) == Desire.laneChangeRight
  assert a.step(stale=service) == Desire.none and not a.atc.direction


def test_feedback_requires_both_lamp_and_spas_and_times_out():
  for lamp, active in ((0, True), (2, False)):
    a = Approach()
    a.signal()
    a.cs.blinkerLamp, a.sensors.signalActive = lamp, active
    for _ in range(60):
      assert a.step() == Desire.none
    assert not a.atc.direction


def test_completed_change_and_cancel_during_signal():
  a = Approach()
  a.signal()
  assert a.step(25) == Desire.laneChangeRight
  a.model.meta.desireState[4] = 0.
  assert a.step(12) == Desire.none and not a.atc.direction
  assert not a.atc.suppress_guidance(Guidance(a.route, a.command, a.distance, a.tail, a.now))
  for change in ('reroute', 'stalk', 'stop', 'map', 'new command', 'fix'):
    a = Approach()
    a.signal()
    a.step(18)
    match change:
      case 'reroute':
        a.route += 1
      case 'stalk':
        a.cs.rightBlinkerStalkCount += 1
      case 'stop':
        a['carControl'].latActive = False
      case 'new command':
        a.command = 10
    assert a.step(map_ok=change != 'map', fix=a.now - 2_000_000_000 if change == 'fix' else None) == Desire.none
    assert not a.atc.direction


def test_junction_evidence_and_right_only_policy():
  for code in (21, 24, 13, 8):
    a = Approach(code)
    assert a.step(40) == Desire.none and not a.atc.direction
  a = Approach(15)
  a.cs.vEgo = TURN.max_speed_mps + .1
  assert a.step(20) == Desire.none and not a.atc.direction
  a = Approach(10)
  a.model.roadEdgeStds = []
  assert a.step(24) == Desire.none and not a.atc.direction
  a = Approach()
  assert a.step(24, move=False) == Desire.none and not a.atc.direction
  a = Approach()
  assert a.step(20, fix=a.now) == Desire.none and not a.atc.direction


def test_confirm_fresh_dashes_immediately_after_solid():
  a = Approach()
  a.cs.rightLaneLine = 11
  a.step(10)
  a.cs.rightLaneLine = 10
  assert a.step(4) == Desire.none and not a.atc.direction
  a.step()
  assert a.atc.direction == Direction.right
  assert a.step(14, move=False) == Desire.none and not a.atc.direction


@pytest.mark.parametrize('reason', ['solid', 'inner_solid', 'unknown', 'other_color', 'bsd', 'space', 'gap'])
def test_dashed_confirmation_restarts_after_interruption(reason):
  a = Approach()
  a.step(6)
  assert a.atc.clear_since and not a.atc.direction
  if reason == 'gap':
    a.now += 200_000_000
  elif reason == 'bsd':
    a.sensors.rightBlocked = True
  elif reason == 'space':
    a.model.meta.laneChangeAvailableRight = False
  else:
    a.cs.rightLaneLine = {'solid': 11, 'inner_solid': 14, 'unknown': -1, 'other_color': 20}[reason]
  a.step()
  assert not a.atc.direction and not a.atc.clear_since
  a.cs.rightLaneLine = 10
  a.sensors.rightBlocked = False
  a.model.meta.laneChangeAvailableRight = True
  a.step(4)
  assert not a.atc.direction
  a.step()
  assert a.atc.direction == Direction.right


@pytest.mark.parametrize('stamp', [0, 100_150_000_000, 101_000_000_000])
def test_republishing_a_single_lane_sample_cannot_confirm_dashes(stamp):
  a = Approach()
  a.step(10, lane_stamp=stamp)
  assert not a.atc.used and not a.atc.direction


def test_five_samples_required_even_if_the_clock_advances_faster():
  a = Approach()
  a.step(3)
  for _ in range(3):
    a.now += 50_000_000
    a.step()
    assert not a.atc.direction
  a.step()
  assert a.atc.direction == Direction.right


@pytest.mark.parametrize('reason', ['stale', 'rewind', 'solid', 'inner_solid', 'cancel'])
def test_live_veto_while_changing_lanes(reason):
  a = Approach()
  a.signal()
  assert a.step(25) == Desire.laneChangeRight
  if reason == 'cancel':
    a.sensors.cancelButtonCount += 1
  elif reason in ('solid', 'inner_solid'):
    a.cs.rightLaneLine = 11 if reason == 'solid' else 14
  stamp = {'stale': a.now - 300_000_000, 'rewind': a.now - 1}.get(reason)
  assert a.step(lane_stamp=stamp) == Desire.none and not a.atc.direction
  assert a.atc.withdraw_desire and a.atc.owns_signal


@pytest.mark.parametrize('command', [10, 15, 20, 23])
@pytest.mark.parametrize('multiple', [True, False])
def test_projected_target_front_gap(command, multiple):
  a = Approach(command)
  side = 'Left' if command == 15 else 'Right'
  lead = {'present': True, 'dRel': 32., 'vRel': -10.}
  radar = a['radarState']
  if multiple:
    setattr(radar, 'leads' + side, [{'present': True, 'dRel': 55.}, lead])
  else:
    setattr(radar, 'lead' + side, lead)
  assert a.step(17) == Desire.none and not a.atc.direction
  setattr(radar, 'leads' + side, [])
  setattr(radar, 'lead' + side, {'present': True, 'dRel': 32., 'vRel': -8.})
  setattr(radar, 'leadRight' if command == 15 else 'leadLeft', lead)
  a.signal()
  setattr(radar, 'lead' + side, lead)
  assert a.step() == Desire.none and not a.atc.direction


@pytest.mark.parametrize('command', [10, 15, 20, 23])
@pytest.mark.parametrize('reason', ['cancel', 'between_frames', 'stalk', 'countersteer'])
def test_driver_veto_while_confirming_prevents_same_point_retry(command, reason):
  a = Approach(command)
  a.sensors.cancelButtonCount = 255
  a.step(10 if a.turn else 5)
  assert a.atc.clear_since and not a.atc.direction
  if reason == 'cancel':
    a.cs.buttonEvents = [{'type': 'cancel', 'pressed': True}]
  elif reason == 'between_frames':
    a.sensors.cancelButtonCount = 0
  elif reason == 'stalk':
    a.cs.rightBlinkerStalkCount += 1
  else:
    a.cs.steeringPressed = True
    a.cs.steeringTorque = -2. if command == 15 else 2.
  a.step(map_ok=False)
  a.cs.buttonEvents = []
  a.cs.steeringPressed = False
  assert a.step(20) == Desire.none and not a.atc.direction
  a.tail -= 150
  a.distance = 30. if a.turn else 190.
  a.signal()
