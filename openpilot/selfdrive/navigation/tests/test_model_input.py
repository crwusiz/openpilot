from dataclasses import dataclass
from unittest.mock import MagicMock

import numpy as np
import pytest

from openpilot.common.testing import mutable_stub
from openpilot.cereal import log
from openpilot.selfdrive.navigation.helpers import navigation_input
from openpilot.selfdrive.navigation.model_input import NavigationInput
from openpilot.selfdrive.navigation.tbt import Maneuver, tbt_route_id


@dataclass(frozen=True, slots=True)
class ClockConfig:
  now_ns: int = 100_000_000_000


CLOCK = ClockConfig()


class Messages(dict):
  def __init__(self):
    super().__init__((key, log.Event.new_message().init(key)) for key in ('navInstruction', 'naviTbt'))
    self.valid = dict.fromkeys(self, True)
    self.logMonoTime = dict.fromkeys(self, CLOCK.now_ns)
    nav = self['naviTbt']
    nav.active = nav.connected = nav.guidanceValid = True
    nav.naviType, nav.turnType, nav.distance, nav.destinationDistance = 1, 104, 123, 2123
    nav.sessionId, nav.routeEpoch, nav.guidanceSeq = 1234, 4, 2
    nav.guidanceAge, nav.guidanceMonoTime = .5, CLOCK.now_ns - 500_000_000
    self['navInstruction'].external = True
    self['navInstruction'].routeId = tbt_route_id(nav)


@pytest.fixture
def sample():
  sm = Messages()
  client = MagicMock(frame_id=1)
  client.is_connected.return_value = True
  client.recv.return_value = mutable_stub(width=256, height=256, data=bytearray([128] * 65536))
  client.timestamp_sof = sm['navInstruction'].routeId
  client.timestamp_eof = CLOCK.now_ns
  return sm, NavigationInput(client)


@pytest.mark.parametrize('code, expected', [(104, 20), (1067, 20), (105, 21), (1058, 21), (6, 23), (1070, 23), (7, 24),
                                            (1061, 24), (12, 15), (1002, 15), (13, 10), (1003, 10)])
def test_tbt_against_original_time_and_raw_raster(sample, code, expected):
  sm, client = sample
  sm['naviTbt'].turnType = code
  inputs, cue = client.update(sm, 20., CLOCK.now_ns)
  assert cue.command == expected and cue.tail == 2000 and cue.distance == pytest.approx(113)
  vector = inputs['navigation']
  assert vector.shape == (47,) and vector.dtype == np.float32 and np.flatnonzero(vector).tolist() == [expected, 46]
  assert vector[-1] == pytest.approx(1.13) and vector[expected] == 1
  # The received buffer is reused by VisionIPC.
  client.client.recv.return_value.data[0] = 0
  assert inputs['nav_map'][0, 0] == 128
  client.client.recv.return_value = None
  assert client.update(sm, 20., CLOCK.now_ns + 100_000_000)[1].distance == pytest.approx(111)
  assert 'nav_map' not in client.update(sm, 20., CLOCK.now_ns + 500_000_000)[0]
  sm.logMonoTime = dict.fromkeys(sm, CLOCK.now_ns + 1_500_000_000)
  assert client.update(sm, 20., CLOCK.now_ns + 1_500_000_000) == ({}, None)


@pytest.mark.parametrize('key,value', [('turnType', 1008), ('turnType', 117), ('naviType', -1), ('unprotectedLeft', True),
                                       ('connected', False), ('active', False), ('guidanceValid', False), ('routeEpoch', 5),
                                       ('guidanceSeq', 0), ('guidanceAge', float('nan')), ('sessionId', 0),
                                       ('guidanceMonoTime', 0), ('guidanceMonoTime', CLOCK.now_ns + 1), ('distance', 4), ('distance', -1)])
def test_no_reuse_or_premature_next_turn(sample, key, value):
  sm, client = sample
  nav = sm['naviTbt']
  nav.nextDistance, nav.nextTurnType = 300, 13
  assert client.update(sm, 20., CLOCK.now_ns)[1]
  setattr(nav, key, value)
  assert client.update(sm, 20., CLOCK.now_ns) == ({}, None)


def test_map_and_native_source_lifetime(sample):
  sm, client = sample
  inst = sm['navInstruction']
  inst.external, inst.routeId = False, 100
  inst.allManeuvers = [{'type': 'fork', 'modifier': 'slight left', 'distance': 100.}]
  assert client.update(sm, 20., CLOCK.now_ns) == ({}, None)  # phone still active
  sm['naviTbt'].active = False
  inputs, cue = client.update(sm, 20., CLOCK.now_ns)
  assert 'nav_map' not in inputs and cue.command == 24 and cue.fix == 0
  client.client.timestamp_sof = 100
  assert 'nav_map' in client.update(sm, 20., CLOCK.now_ns)[0]
  client.client.recv.return_value.width = 10
  assert 'nav_map' not in client.update(sm, 20., CLOCK.now_ns)[0]
  client.client.recv.side_effect = RuntimeError
  assert 'nav_map' not in client.update(sm, 20., CLOCK.now_ns)[0]
  assert client.update(sm, 20., CLOCK.now_ns + 2_000_000_000) == ({}, None)


def test_tmap_only_accepts_its_own_codes(sample):
  sm, client = sample
  nav = sm['naviTbt']
  nav.naviType = 0
  for code, expected in ((12, 15), (13, 10), (104, 20), (105, 21), (114, 20), (115, 21)):
    nav.turnType = code
    assert client.update(sm, 20., CLOCK.now_ns)[1].command == expected
  nav.turnType = 1067
  assert client.update(sm, 20., CLOCK.now_ns) == ({}, None)


def test_mapbox_uses_first_upcoming_trained_maneuver():
  steps = [Maneuver('depart', '', 0), Maneuver('turn', 'left', 2), Maneuver('merge', 'left', 9),
           Maneuver('notification', 'right', 10), Maneuver('turn', 'right', float('nan')), Maneuver('off ramp', 'left', 205)]
  vector = navigation_input(steps, 5.)
  assert vector[21] == 1 and vector[-1] == 2 and vector.sum() == 3
  assert not navigation_input(steps, 210.).any()
