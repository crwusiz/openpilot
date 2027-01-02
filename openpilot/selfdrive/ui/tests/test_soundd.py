import threading

import numpy as np
import pytest

from openpilot.common.test import OpenpilotTestCase
from openpilot.cereal import log, messaging
from openpilot.cereal.messaging import SubMaster, PubMaster
from openpilot.selfdrive.controls.lib.atc_checks import COMMAND
from openpilot.selfdrive.ui import soundd
from openpilot.selfdrive.ui.soundd import SELFDRIVE_STATE_TIMEOUT, check_selfdrive_timeout_alert

AudibleAlert = log.SelfdriveState.AudibleAlert


class TestSoundd(OpenpilotTestCase):
  def test_check_selfdrive_timeout_alert(self, mocker):
    sm = SubMaster(['selfdriveState'])
    pm = PubMaster(['selfdriveState'])

    cs = messaging.new_message('selfdriveState')
    cs.selfdriveState.enabled = True
    threading.Timer(0.01, pm.send, args=("selfdriveState", cs)).start()
    sm.update(100)
    assert sm.updated['selfdriveState']

    sm.recv_time['selfdriveState'] = 0
    clock = mocker.patch("openpilot.selfdrive.ui.soundd.time.monotonic", return_value=SELFDRIVE_STATE_TIMEOUT)
    assert not check_selfdrive_timeout_alert(sm)

    clock.return_value = SELFDRIVE_STATE_TIMEOUT + 0.1
    assert check_selfdrive_timeout_alert(sm)

    clock.return_value = SELFDRIVE_STATE_TIMEOUT + 10
    assert not check_selfdrive_timeout_alert(sm)

  # TODO: add test with micd for checking that soundd actually outputs sounds


@pytest.fixture
def atc_sound(monkeypatch):
  now = 100_000_000_000
  monkeypatch.setattr(soundd.time, "monotonic_ns", lambda: now)
  sm = SubMaster(['selfdriveState', 'modelV2'])
  state = messaging.new_message('selfdriveState', valid=True, logMonoTime=now)
  state.selfdriveState.enabled = state.selfdriveState.active = True
  model = messaging.new_message('modelV2', valid=True, logMonoTime=now)
  meta = model.modelV2.meta
  meta.navModel = meta.navMapValid = True
  meta.atcDirection, meta.navCommand, meta.desire = 'left', COMMAND.turn_left, 'turnLeft'
  sm.update_msgs(now * 1e-9, [state, model])
  return soundd.Soundd(), sm, meta


@pytest.mark.parametrize('direction,command,desire', [('left', COMMAND.turn_left, 'turnLeft'), ('right', COMMAND.turn_right, 'turnRight')])
def test_atc_beeps_once_per_confirmed_turn(atc_sound, direction, command, desire):
  player, sm, meta = atc_sound
  meta.atcDirection, meta.navCommand, meta.desire = 'none', command, 'none'
  meta.atcTurnSpeed = 5.
  player.get_audible_alert(sm)
  assert player.current_alert == AudibleAlert.none
  meta.atcDirection = direction
  player.get_audible_alert(sm)
  assert player.current_alert == AudibleAlert.none  # waiting for the lamp

  meta.desire = desire
  player.get_audible_alert(sm)
  assert player.current_alert == soundd.ATC_BEEP
  clip = player.loaded_sounds[soundd.ATC_BEEP]
  assert clip.dtype == np.float32 and clip.ndim == 1
  assert 0.8 * soundd.SAMPLE_RATE < clip.size <= soundd.SAMPLE_RATE
  assert 0 < np.max(np.abs(clip[:soundd.SAMPLE_BUFFER])) <= 1
  first = player.get_sound_data(soundd.SAMPLE_BUFFER)
  player.get_audible_alert(sm)
  rest = player.get_sound_data(len(clip))
  np.testing.assert_array_equal(np.concatenate((first, rest))[:len(clip)], clip * player.current_volume)
  assert not rest[-soundd.SAMPLE_BUFFER:].any()
  for _ in range(3):
    player.get_audible_alert(sm)
    assert player.current_alert == AudibleAlert.none

  meta.atcDirection, meta.desire = 'none', 'none'
  player.get_audible_alert(sm)
  meta.atcDirection, meta.desire = direction, desire
  player.get_audible_alert(sm)
  assert player.current_alert == soundd.ATC_BEEP


@pytest.mark.parametrize('reason', ['manual', 'lane_change', 'exit', 'wrong_side', 'no_map', 'no_nav', 'disengaged', 'inactive',
                                    'invalid_model', 'invalid_state', 'stale_model', 'stale_state', 'no_update'])
def test_atc_sound_ignores_unconfirmed_or_unavailable_turns(atc_sound, reason):
  player, sm, meta = atc_sound
  if reason == 'manual':
    meta.atcDirection = 'none'
  elif reason == 'lane_change':
    meta.desire = 'laneChangeLeft'
  elif reason == 'exit':
    meta.atcDirection, meta.navCommand, meta.desire = 'right', COMMAND.exit_right, 'laneChangeRight'
  elif reason == 'wrong_side':
    meta.navCommand = COMMAND.turn_right
  elif reason == 'no_map':
    meta.navMapValid = False
  elif reason == 'no_nav':
    meta.navModel = False
  elif reason == 'disengaged':
    sm['selfdriveState'].enabled = False
  elif reason == 'inactive':
    sm['selfdriveState'].active = False
  elif reason in ('invalid_model', 'invalid_state'):
    sm.valid['modelV2' if reason == 'invalid_model' else 'selfdriveState'] = False
  elif reason in ('stale_model', 'stale_state'):
    sm.logMonoTime['modelV2' if reason == 'stale_model' else 'selfdriveState'] -= soundd.ATC_MAX_AGE_NS
  else:
    sm.updated['modelV2'] = False
  player.get_audible_alert(sm)
  assert player.current_alert == AudibleAlert.none


@pytest.mark.parametrize('already_playing', [True, False])
def test_atc_sound_never_delays_or_replays_after_a_warning(atc_sound, already_playing):
  player, sm, meta = atc_sound
  if not already_playing:
    player.get_audible_alert(sm)
    assert player.current_alert == soundd.ATC_BEEP
    player.get_sound_data(soundd.SAMPLE_BUFFER)
  sm['selfdriveState'].alertSound = 'warningImmediateSystem'
  player.get_audible_alert(sm)
  assert player.current_alert == AudibleAlert.warningImmediateSystem and player.current_sound_frame == 0
  sm['selfdriveState'].alertSound = 'none'
  player.get_audible_alert(sm)
  assert player.current_alert == AudibleAlert.none

  # A stale or invalid idle message must not re-arm the same turn.
  for valid, age in ((False, 0), (True, soundd.ATC_MAX_AGE_NS)):
    sm.valid['modelV2'] = valid
    sm.logMonoTime['modelV2'] = sm.logMonoTime['selfdriveState'] - age
    meta.atcDirection = 'none'
    player.get_audible_alert(sm)
    sm.valid['modelV2'] = True
    sm.logMonoTime['modelV2'] = sm.logMonoTime['selfdriveState']
    meta.atcDirection = 'left'
    player.get_audible_alert(sm)
    assert player.current_alert == AudibleAlert.none


def test_selfdrive_timeout_preempts_atc_sound(atc_sound, monkeypatch):
  player, sm, _ = atc_sound
  player.get_audible_alert(sm)
  assert player.current_alert == soundd.ATC_BEEP
  sm.updated['selfdriveState'] = False
  monkeypatch.setattr(soundd.time, 'monotonic', lambda: sm.recv_time['selfdriveState'] + SELFDRIVE_STATE_TIMEOUT + 0.1)
  player.get_audible_alert(sm)
  assert player.current_alert == AudibleAlert.warningImmediateSystem and player.selfdrive_timeout_alert


def test_missing_optional_clip_preserves_regular_alerts(atc_sound, monkeypatch):
  _, sm, _ = atc_sound
  monkeypatch.setitem(soundd.sound_list, soundd.ATC_BEEP, ('missing-atc.wav', 1, 1.))
  player = soundd.Soundd()
  player.get_audible_alert(sm)
  assert player.current_alert == AudibleAlert.none
  sm['selfdriveState'].alertSound = 'beep'
  player.get_audible_alert(sm)
  assert player.current_alert == AudibleAlert.beep
  assert player.get_sound_data(soundd.SAMPLE_RATE).any()
