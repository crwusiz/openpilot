from unittest.mock import Mock

import numpy as np
import pytest

from openpilot.common.testing import stub
from openpilot.cereal import log
from openpilot.selfdrive.controls.lib.auto_turn import AutoTurn
from openpilot.selfdrive.modeld.nav_control import DesireHistory, NavControl
from openpilot.selfdrive.navigation.model_input import Guidance, NavigationInput

NOW = 100_000_000_000


def test_noo_can_start_off_and_reenable_without_reusing_the_map():
  flags = {'NavigationEnabled': True, 'NavModelEnabled': False, 'AutoTurnControl': True}
  client = Mock(timestamp_sof=1, timestamp_eof=NOW, frame_id=1)
  client.recv.return_value = stub(width=256, height=256, data=bytes(65536))
  nav = NavControl(stub(get_bool=flags.get), NavigationInput(client), None)
  instruction = log.NavInstruction.new_message(routeId=1, allManeuvers=[{'type': 'fork', 'modifier': 'right', 'distance': 90.}])
  sm = Mock(valid={'navInstruction': True}, logMonoTime={'navInstruction': NOW})
  sm.__getitem__ = Mock(side_effect={'navInstruction': instruction, 'naviTbt': log.Event.new_message().init('naviTbt')}.__getitem__)

  def step(offset):
    inputs = nav.update(sm, 10., NOW + offset)
    model = log.ModelDataV2.new_message()
    nav.fill_meta(model, True)
    assert not nav.atc_enabled and not model.meta.atcDirection.raw
    return inputs, model.meta

  inputs, meta = step(0)
  assert not inputs and not meta.navModel
  client.recv.assert_not_called()
  flags['NavModelEnabled'] = True
  inputs, meta = step(50_000_000)
  assert set(inputs) == {'nav_map', 'navigation'} and meta.navModel and meta.navMapValid and meta.navCommand
  flags['NavModelEnabled'] = False
  inputs, meta = step(100_000_000)
  assert not inputs and not meta.navModel and not meta.navMapValid and not meta.navCommand
  assert nav.cue is None and nav.navigation.image is None
  flags['NavModelEnabled'] = True
  client.recv.return_value = None
  inputs, meta = step(150_000_000)
  assert set(inputs) == {'navigation'} and meta.navModel and not meta.navMapValid


@pytest.mark.parametrize('switch', ['NavigationEnabled', 'NavModelEnabled', 'AutoTurnControl'])
@pytest.mark.parametrize('command,desire', [(10, log.Desire.turnRight), (20, log.Desire.laneChangeRight)])
def test_disable_withdraws_automatic_request_and_keeps_lamp_guard(switch, command, desire):
  flags = dict.fromkeys(('NavigationEnabled', 'NavModelEnabled', 'AutoTurnControl'), True)
  cue = Guidance(1, command, 15., 100, NOW)
  source = Mock(vehicle_map=False)
  source.update.return_value = ({'nav_map': np.zeros((256, 256)), 'navigation': np.zeros(47)}, cue)
  atc = AutoTurn()
  nav = NavControl(stub(get_bool=flags.get), source, atc)
  sm = {key: log.Event.new_message().init(key) for key in ('carState', 'carControl', 'atcSensors')}
  nav.update(sm, 5., NOW)
  atc.used = atc.approaching = True
  atc.direction, atc.desire = log.LaneChangeDirection.right, desire
  first = log.ModelDataV2.new_message()
  nav.fill_meta(first, True)
  assert nav.last_model is not None and first.meta.atcDirection.raw and first.meta.desire == desire
  assert (first.meta.laneChangeState == log.LaneChangeState.laneChangeStarting) == (command == 20)

  flags[switch] = False
  inputs = nav.update(sm, 5., NOW + 50_000_000)
  second = log.ModelDataV2.new_message()
  second.meta.desire = log.Desire.laneChangeLeft
  nav.fill_meta(second, True)
  assert not nav.atc_enabled and not second.meta.atcDirection.raw and second.meta.desire == log.Desire.laneChangeLeft
  assert nav.last_model is None and not atc.direction and not atc.desire and atc.owns_signal
  assert bool(inputs) == second.meta.navModel == second.meta.navMapValid == (switch == 'AutoTurnControl')
  assert second.meta.navCommand == (command if switch == 'AutoTurnControl' else 0)
  nav.update(sm, 5., NOW + 1_100_000_000)
  assert not atc.owns_signal


def test_disabling_atc_withdraws_only_automatic_pulses():
  history = DesireHistory((132, 1, 8), np.float32)
  pulses = np.eye(8, dtype=np.float32)
  manual = pulses[log.Desire.laneChangeRight]
  automatic = pulses[log.Desire.turnLeft]
  empty = np.zeros(8, dtype=np.float32)
  assert history.update(manual, False, False) is None
  assert history.update(automatic, True, False) is None
  assert history.update(empty, True, False) is None
  restored = history.update(manual, False, True)
  assert restored is not None and restored.sum() == 1
  np.testing.assert_equal(restored[-3, 0], manual)
  assert history.update(empty, False, True) is None
  assert history.update(automatic, True, False) is None
  for _ in range(132):
    assert history.update(empty, True, False) is None
  assert history.update(empty, False, True) is None


@pytest.mark.parametrize('reason', ['countersteer', 'map_loss', 'new_junction', 'completed', 'signal_only'])
def test_atc_cancellation_removes_automatic_pulse_before_inference(reason):
  from openpilot.selfdrive.controls.tests.test_auto_turn import Approach

  a = Approach()
  a.signal()
  if reason != 'signal_only':
    assert a.step(31) == log.Desire.laneChangeRight
  history = DesireHistory((132, 1, 8), np.float32)
  pulses = np.eye(8, dtype=np.float32)
  manual = pulses[log.Desire.laneChangeLeft]
  history.update(manual, False, False)
  if a.atc.desire:
    history.update(pulses[a.atc.desire], True, False)

  source = Mock(vehicle_map=False)
  nav = NavControl(stub(get_bool=lambda _: True), source, a.atc)
  nav.last_model = a.model
  if reason in ('countersteer', 'signal_only'):
    a.cs.steeringPressed, a.cs.steeringTorque = True, 2.
  if reason == 'new_junction':
    a.tail -= 150
  if reason == 'completed':
    a.model.meta.desireState[4] = 0.
  now = a.now + 50_000_000
  a.logMonoTime = dict.fromkeys(a, now)
  cue = Guidance(a.route, a.command, a.distance - 1., a.tail, now)
  source.update.return_value = ({} if reason == 'map_loss' else {'nav_map': np.zeros((256, 256))}, cue)
  nav.update(a, a.cs.vEgo, now)
  assert nav.atc_enabled and not a.atc.direction and not a.atc.desire
  restored = history.update(np.zeros(8), False, nav.clear_atc)
  if reason in ('completed', 'signal_only'):
    assert not nav.clear_atc and restored is None
  else:
    assert nav.clear_atc and restored is not None and restored.sum() == 1
    np.testing.assert_equal(restored[-2, 0], manual)
  nav.update(a, a.cs.vEgo, now + 50_000_000)
  assert not nav.clear_atc


def test_vehicle_map_survives_in_noo_but_only_receiver_map_rearms_atc():
  from openpilot.selfdrive.navigation import FRAME
  from openpilot.selfdrive.navigation.tbt import tbt_route_id

  flags = dict.fromkeys(('NavigationEnabled', 'NavModelEnabled', 'AutoTurnControl'), True)
  keys = ('navInstruction', 'naviTbt', 'carState', 'carControl', 'atcSensors', 'radarState')
  data = {key: log.Event.new_message().init(key) for key in keys}
  sm = Mock(valid=dict.fromkeys(keys, True))
  sm.__getitem__ = Mock(side_effect=data.__getitem__)
  tbt = data['naviTbt']
  tbt.connected = tbt.active = tbt.guidanceValid = True
  tbt.sessionId, tbt.routeEpoch, tbt.naviType, tbt.turnType = 1, 1, 1, 12
  tbt.guidanceSeq, tbt.guidanceMonoTime, tbt.guidanceAge = 2, NOW, 0.
  tbt.distance, tbt.destinationDistance = 25, 3025
  route = tbt_route_id(tbt)
  data['navInstruction'].external, data['navInstruction'].routeId = True, route
  client = Mock(timestamp_sof=route, timestamp_eof=NOW, frame_id=FRAME.frame_id(1, True))
  image = stub(width=256, height=256, data=bytes([17]) * 65536)
  client.recv.return_value = image
  atc = AutoTurn()
  control = NavControl(stub(get_bool=flags.get), NavigationInput(client), atc)

  def step(index, have_map, armed=False):
    now = NOW + index * 50_000_000
    sm.logMonoTime = dict.fromkeys(keys, now)
    inputs = control.update(sm, 5., now)
    result = log.ModelDataV2.new_message()
    control.fill_meta(result, True)
    assert control.atc_enabled is armed and result.meta.navMapValid is have_map
    assert not result.meta.atcTurnSpeed and not result.meta.atcDirection.raw and not atc.desire
    if have_map:
      assert result.meta.navCommand == 15 and inputs['nav_map'][0, 0] == 17

  step(0, True)
  client.recv.return_value = None
  step(1, True)  # retained frame must retain its source
  step(10, False)  # expiry is not a return to receiver GPS
  flags['NavModelEnabled'] = False
  step(11, False)
  flags['NavModelEnabled'] = True
  step(12, False)
  client.recv.return_value = image
  client.frame_id = FRAME.frame_id(13, False)
  client.timestamp_sof = route + 1
  client.timestamp_eof = NOW + 650_000_000
  step(13, False)
  client.timestamp_sof = route
  step(14, True, armed=True)
  assert not atc.approaching
  client.frame_id = FRAME.frame_id(15, True)
  client.timestamp_sof = 0
  client.timestamp_eof = NOW + 750_000_000
  step(15, False)  # vehicle GPS selected while the route has no usable raster
  client.timestamp_sof = route
  client.frame_id = FRAME.frame_id(14, False)
  client.timestamp_eof = NOW + 700_000_000
  step(16, False)  # delayed receiver frame, younger than 500 ms but older than the handover
  client.timestamp_eof = NOW + 850_000_000
  step(17, True, armed=True)
  assert FRAME.frame_id(1 << 31, False) == 0
