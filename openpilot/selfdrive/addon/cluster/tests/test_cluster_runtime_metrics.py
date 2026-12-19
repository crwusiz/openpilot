import importlib.util
import json
from pathlib import Path
import sys
import threading
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest

from openpilot.selfdrive.addon.cluster.cluster_health_guard import ClusterHealthGuard
from openpilot.selfdrive.addon.cluster.cluster_runtime_metrics import ClusterRuntimeMetrics, read_process_resources
from openpilot.selfdrive.addon.cluster.hdmi_display.orange_pi.atc_labels import REASON


@pytest.fixture
def cluster_models(monkeypatch, request):
  messages = {}
  updated = {}

  class SubMaster:
    def __init__(self, services):
      self.services = services
      updated.update(dict.fromkeys(services, False))
      self.updated = updated
      self.valid = dict.fromkeys(services, False)
      self.alive = dict.fromkeys(services, False)
      self.logMonoTime = dict.fromkeys(services, 0)

    def update(self, _timeout):
      # Tests choose which queued services update and the SubMaster health flags.
      pass

    def __getitem__(self, service):
      return messages[service]

  dependencies = {
    "openpilot.cereal": SimpleNamespace(
      log=SimpleNamespace(LongitudinalPlan=SimpleNamespace(LongitudinalPlanSource=SimpleNamespace(e2e=1))),
      messaging=SimpleNamespace(SubMaster=SubMaster),
    ),
    "opendbc.car": SimpleNamespace(structs=SimpleNamespace(CarState=SimpleNamespace(GearShifter=SimpleNamespace(unknown=0, park=1, reverse=4)))),
    "openpilot.common.constants": SimpleNamespace(UnitConverter=lambda: SimpleNamespace()),
    "openpilot.common.swaglog": SimpleNamespace(cloudlog=Mock()),
    "openpilot.common.params": SimpleNamespace(Params=lambda: SimpleNamespace(get=lambda _key: b"1")),
    "openpilot.common.transformations.camera": SimpleNamespace(DEVICE_CAMERAS={}, view_frame_from_device_frame=np.eye(3)),
    "openpilot.common.transformations.orientation": SimpleNamespace(rot_from_euler=Mock()),
    "openpilot.selfdrive.controls.radard": SimpleNamespace(RADAR_TO_CAMERA=1.52),
  }
  for name, dependency in dependencies.items():
    monkeypatch.setitem(sys.modules, name, dependency)
  spec = importlib.util.spec_from_file_location("cluster_models_health_under_test", Path(__file__).parents[1] / "cluster_models.py")
  module = importlib.util.module_from_spec(spec)
  spec.loader.exec_module(module)
  # Exercise real initialization/subscriptions without starting target polling.
  module.threading = SimpleNamespace(RLock=threading.RLock, Thread=lambda **_kwargs: Mock())
  clock = SimpleNamespace(now=100.0)
  module.time = SimpleNamespace(monotonic=lambda: clock.now)
  models = module.ClusterModels(defer_render_updates=True) if getattr(request, 'param', False) else module.ClusterModels()
  return SimpleNamespace(models=models, messages=messages, updated=updated, clock=clock, module=module)


def test_health_does_not_report_unseen_locationd_defaults_as_errors(cluster_models):
  models = cluster_models.models
  assert 'deviceMotion' in models.sm.services
  snapshot = models.get_health_data()
  assert not snapshot['model_seen']
  assert not snapshot['device_motion_seen']
  assert snapshot['device_motion_inputs_ok'] is None
  assert snapshot['device_motion_input_error_total'] == 0
  assert snapshot['model_drop_perc'] is None
  assert snapshot['onroad_started'] is None
  assert not snapshot['car_state_seen']
  assert snapshot['model_age_ms'] is snapshot['device_motion_age_ms'] is snapshot['car_state_age_ms'] is None
  assert not models.is_valid()
  assert not models.get_render_data()[0]
  snapshot['device_motion_input_error_total'] = 100
  assert models.get_health_data()['device_motion_input_error_total'] == 0


def test_health_latches_actual_comm_issue_and_alert_before_render_samples(cluster_models):
  state = cluster_models
  state.updated.update(errorLogMessage=True, selfdriveState=True)
  state.messages['errorLogMessage'] = json.dumps({'msg': {
    'event': 'commIssue', 'invalid': [], 'not_alive': ['modelV2', 'deviceMotion'], 'not_freq_ok': [],
  }, 'process': 1200})
  state.messages['selfdriveState'] = SimpleNamespace(alertType='commIssue/noEntry', alertText1='Communication Issue', alertText2='modelV2')
  state.models._update_health_data()
  state.updated['errorLogMessage'] = False
  state.messages['selfdriveState'] = SimpleNamespace(alertType='', alertText1='', alertText2='')
  state.clock.now += 0.1
  state.models._update_health_data()
  health = state.models.get_health_data()
  assert health['drive_fault_alert'] == '' and health['comm_issue_log_total'] == 1
  events = health['diagnostic_events']
  assert [event['event'] for event in events] == ['drivingAlert', 'commIssue', 'drivingAlert']
  assert events[0]['alert_type'] == 'commIssue/noEntry'
  assert events[1]['not_alive'] == ['modelV2', 'deviceMotion'] and events[1]['process'] == 1200
  assert events[2]['alert_type'] == ''
  assert state.models.get_health_data()['diagnostic_events'] == ()


def _panda_state(overflow, forward, transmit, *, panda_type=10, harness=1, uptime=60, sound=0):
  def controller(**fields):
    return SimpleNamespace(totalRxCnt=0, totalTxLostCnt=0, totalErrorCnt=0, canCoreResetCnt=0,
                           busOff=False, irq1CallRate=0, **fields)

  return SimpleNamespace(pandaType=panda_type, harnessStatus=harness, uptime=uptime, txBufferOverflow=overflow, interruptLoad=0.93,
                         soundOutputLevel=sound, canState0=controller(totalFwdCnt=forward, totalTxCnt=0),
                         canState1=controller(totalFwdCnt=0, totalTxCnt=0),
                         canState2=controller(totalFwdCnt=0, totalTxCnt=transmit))


def _observe_panda(state, panda, elapsed=0.0, valid=True):
  state.clock.now += elapsed
  state.updated['pandaStates'] = True
  state.models.sm.valid['pandaStates'] = valid
  state.messages['pandaStates'] = [] if panda is None else [panda]
  state.models._update_health_data()
  return state.models.get_health_data()


def test_health_logs_first_panda_tx_overflow_and_retains_throttled_deltas(cluster_models):
  assert 'pandaStates' in cluster_models.models.sm.services
  assert not _observe_panda(cluster_models, _panda_state(7062, 10000, 9000))['diagnostic_events']
  first = _observe_panda(cluster_models, _panda_state(7144, 10250, 9168), 0.25)
  event, = first['diagnostic_events']
  assert event['event'] == 'pandaTxPressure'
  assert event['mono'] == 100.25 and event['interval_ms'] == 250
  assert event['tx_buffer_overflow'] == 7144 and event['tx_buffer_overflow_delta'] == 82
  assert event['controllers'][0]['fwd_attempts'] == 250
  assert event['controllers'][2]['tx_fifo'] == 168 and event['controllers'][2]['controller'] == 2
  assert event['harness'] == 1 and event['interrupt_load_pct'] == 93.0
  assert ClusterHealthGuard().update(first, 100.25) is None

  assert not _observe_panda(cluster_models, _panda_state(7164, 10400, 9298), 0.25)['diagnostic_events']
  assert not _observe_panda(cluster_models, _panda_state(7174, 10550, 9438), 0.25)['diagnostic_events']
  later = _observe_panda(cluster_models, _panda_state(7174, 10600, 9488), 0.5)
  event, = later['diagnostic_events']
  assert event['interval_ms'] == 1000 and event['tx_buffer_overflow_delta'] == 30
  assert event['controllers'][0]['fwd_attempts'] == 350 and event['controllers'][2]['tx_fifo'] == 320
  assert not _observe_panda(cluster_models, _panda_state(7174, 10610, 9498), 1.0)['diagnostic_events']


def test_panda_pressure_preserves_pre_overflow_fifo_rates_on_publisher_clock(cluster_models):
  def sample(step, overflow, tx):
    cluster_models.models.sm.logMonoTime['pandaStates'] = 90_000_000_000 + step * 100_000_000
    panda = _panda_state(overflow, step * 300, tx, sound=175 if step == 20 else 1)
    panda.canState2.irq1CallRate = 958 if overflow else 2406
    return _observe_panda(cluster_models, panda, 0.96 if step == 30 else 0.12)['diagnostic_events']

  for i in range(20):
    assert not sample(i, 0, i * 300)
  assert not sample(20, 0, 5920)
  event, = sample(21, 9, 6140)
  assert event['boot_ns'] == 92_100_000_000
  assert event['tx_buffer_overflow_delta'] == 9
  before = event['before_overflow']
  assert len(before) == 14
  assert before[-1]['boot_ns'] == 92_000_000_000 and before[-1]['interval_ms'] == 100
  assert before[-1]['fwd_attempts'] == [300, 0, 0] and before[-1]['tx_fifo'] == [0, 0, 220]
  assert before[-1]['sound_output_level'] == 175 and event['sound_output_level'] == 1
  assert event['irq1_hz'] == [0, 0, 958]
  assert before[-2]['tx_fifo'] == [0, 0, 300]
  assert not sample(22, 10, 6360)
  event, = sample(30, 40, 8000)
  assert 'before_overflow' not in event
  assert not sample(1, 50, 8100)  # Source clock reset.
  event, = sample(2, 56, 8200)
  assert 'before_overflow' not in event and event['tx_buffer_overflow_delta'] == 6


@pytest.mark.parametrize('interrupted, valid', [
  (_panda_state(102, 210, 108), False),
  (None, True),
  (_panda_state(102, 210, 108, panda_type=0), True),
  (_panda_state(102, 210, 108, panda_type=9), True),
  (_panda_state(102, 210, 108, harness=2), True),
  (_panda_state(102, 210, 108, uptime=0), True),
  (_panda_state(102, 0, 108), True),
  (_panda_state(0, 210, 108), True),
])
def test_health_does_not_report_panda_overflow_across_invalid_or_reset_samples(cluster_models, interrupted, valid):
  assert not _observe_panda(cluster_models, _panda_state(100, 200, 100))['diagnostic_events']
  assert not _observe_panda(cluster_models, interrupted, 0.25, valid)['diagnostic_events']


def test_health_discards_pending_panda_deltas_after_restart(cluster_models):
  _observe_panda(cluster_models, _panda_state(100, 200, 100))
  assert _observe_panda(cluster_models, _panda_state(120, 300, 180), 0.25)['diagnostic_events']
  assert not _observe_panda(cluster_models, _panda_state(140, 400, 260), 0.25)['diagnostic_events']
  assert not _observe_panda(cluster_models, _panda_state(0, 0, 0, uptime=0), 0.25)['diagnostic_events']
  assert not _observe_panda(cluster_models, _panda_state(0, 300, 300, uptime=1), 0.5)['diagnostic_events']
  event, = _observe_panda(cluster_models, _panda_state(10, 400, 390, uptime=1), 0.25)['diagnostic_events']
  assert event['interval_ms'] == 250 and event['tx_buffer_overflow_delta'] == 10


def test_manager_pid_changes_are_recorded_once_and_comm_issue_queue_is_bounded(cluster_models):
  state = cluster_models
  state.updated['managerState'] = True
  process = SimpleNamespace(name='modeld', pid=1200, running=True, shouldBeRunning=True, exitCode=0)
  encoder = SimpleNamespace(name='stream_encoderd', pid=1300, running=True, shouldBeRunning=True, exitCode=0)
  state.messages['managerState'] = SimpleNamespace(processes=[process, encoder])
  state.models._update_health_data()
  state.models._update_health_data()
  health = state.models.get_health_data()
  assert health['modeld_pid'] == 1200 and len(health['diagnostic_events']) == 1
  assert ('stream_encoderd', 1300, True, True, 0) in health['diagnostic_events'][0]['processes']
  process.pid = 1400
  state.models._update_health_data()
  assert state.models.get_health_data()['modeld_pid'] == 1400
  encoder.running, encoder.exitCode = False, -6
  state.models._update_health_data()
  event, = state.models.get_health_data()['diagnostic_events']
  assert ('stream_encoderd', 1300, False, True, -6) in event['processes']
  encoder.pid, encoder.running, encoder.exitCode = 1500, True, 0
  state.models._update_health_data()
  event, = state.models.get_health_data()['diagnostic_events']
  assert ('stream_encoderd', 1500, True, True, 0) in event['processes']
  state.updated['managerState'] = False
  state.updated['errorLogMessage'] = True
  state.messages['errorLogMessage'] = json.dumps({'msg': {'event': 'commIssue', 'not_alive': ['modelV2']}})
  for _ in range(40):
    state.models._update_health_data()
  health = state.models.get_health_data()
  assert len(health['diagnostic_events']) == 16 and health['comm_issue_log_total'] == 40


def test_received_model_failure_is_latched_without_comm_count_or_repeated_polling(cluster_models):
  state = cluster_models
  state.updated['errorLogMessage'] = True
  state.messages['errorLogMessage'] = json.dumps({
    'msg': 'big model failed, fall back to small', 'filename': 'modeld.py', 'module': 'modeld',
    'ctx': {'daemon': 'modeld', 'private': 'never copy'}, 'process': 52780, 'created': 1794967714.5,
    'exc_info': 'Traceback (most recent call last):\n  File "modeld.py", line 437, in main\nRuntimeError: GPU timed out',
  })
  state.models._update_health_data()
  state.updated['errorLogMessage'] = False
  for _ in range(5):
    state.models._update_health_data()
  health = state.models.get_health_data()
  assert health['comm_issue_log_total'] == 0 and health['drive_fault_alert'] == ''
  event, = health['diagnostic_events']
  assert event['event'] == 'modeld_failure' and event['failure_kind'] == 'run_fallback'
  assert event['exception_type'] == 'RuntimeError' and 'GPU timed out' in event['traceback']
  assert event['process'] == 52780 and event['mono'] == state.clock.now and 'ctx' not in event
  assert state.models.get_health_data()['diagnostic_events'] == ()
  # Ordinary commIssue handling and its existing counter remain independent.
  state.updated['errorLogMessage'] = True
  state.messages['errorLogMessage'] = json.dumps({'msg': {'event': 'commIssue', 'not_alive': ['modelV2']}})
  state.models._update_health_data()
  health = state.models.get_health_data()
  assert health['comm_issue_log_total'] == 1 and health['diagnostic_events'][0]['event'] == 'commIssue'


def test_model_failure_events_share_the_existing_bounded_diagnostic_queue(cluster_models):
  state = cluster_models
  state.updated['errorLogMessage'] = True
  state.messages['errorLogMessage'] = json.dumps({
    'msg': 'big model load failed', 'filename': 'modeld.py', 'module': 'modeld', 'ctx': {}, 'process': 52780,
  })
  for _ in range(40):
    state.models._update_health_data()
  health = state.models.get_health_data()
  assert len(health['diagnostic_events']) == 16 and health['comm_issue_log_total'] == 0
  assert all(event['event'] == 'modeld_failure' for event in health['diagnostic_events'])


def test_health_latches_transient_model_drop_and_locationd_errors(cluster_models):
  state = cluster_models
  state.updated.update(modelV2=True, deviceMotion=True)
  state.messages['modelV2'] = SimpleNamespace(frameDropPerc=4.5, modelExecutionTime=0.032)
  state.messages['deviceMotion'] = SimpleNamespace(inputsOK=False, posenetOK=False)
  state.models._update_health_data()
  # Errors recover before the busy render thread samples them.
  state.messages['modelV2'] = SimpleNamespace(frameDropPerc=0.2, modelExecutionTime=0.028)
  state.messages['deviceMotion'] = SimpleNamespace(inputsOK=True, posenetOK=True)
  state.models._update_health_data()
  snapshot = state.models.get_health_data()
  assert snapshot['model_drop_perc'] == 0.2
  assert snapshot['model_drop_peak_perc'] == 4.5
  assert snapshot['model_exec_ms'] == 28.0
  assert snapshot['model_lagging_update_total'] == 1
  assert snapshot['device_motion_inputs_ok']
  assert snapshot['device_motion_posenet_ok']
  assert snapshot['device_motion_input_error_total'] == snapshot['device_motion_posenet_error_total'] == 1
  # Consuming a diagnostic peak does not reset distinct-message counters.
  assert state.models.get_health_data()['model_drop_peak_perc'] == 0.2
  assert state.models.get_health_data()['device_motion_input_error_total'] == 1


def test_health_counts_updated_messages_instead_of_polling_cycles(cluster_models):
  state = cluster_models
  state.updated['deviceMotion'] = True
  state.messages['deviceMotion'] = SimpleNamespace(inputsOK=False, posenetOK=True)
  state.models._update_health_data()
  state.updated['deviceMotion'] = False
  for _ in range(10):
    state.models._update_health_data()
  assert state.models.get_health_data()['device_motion_input_error_total'] == 1


def test_health_uses_selfdrived_strict_drop_threshold(cluster_models):
  state = cluster_models
  state.updated['modelV2'] = True
  for dropped in (0.0, 2.0, 2.01):
    state.messages['modelV2'] = SimpleNamespace(frameDropPerc=dropped, modelExecutionTime=0.030)
    state.models._update_health_data()
  assert state.models.get_health_data()['model_lagging_update_total'] == 1


def test_health_snapshots_device_state_and_ignores_nonfinite_values(cluster_models):
  state = cluster_models
  state.updated['deviceState'] = True
  state.messages['deviceState'] = SimpleNamespace(
    cpuUsagePercent=[32, 89, 57], cpuTempC=[68.5, float('nan'), 72.0], memoryUsagePercent=61, thermalStatus='ok',
  )
  state.models._update_health_data()
  snapshot = state.models.get_health_data()
  assert snapshot['device_state_seen']
  assert snapshot['device_cpu_max_pct'] == 89.0
  assert snapshot['cpu_temp_max_c'] == 72.0
  assert snapshot['device_memory_pct'] == 61.0
  assert snapshot['thermal_status'] == 'ok'


def test_health_missing_and_nonfinite_model_values_remain_unknown(cluster_models):
  state = cluster_models
  state.updated['modelV2'] = True
  state.messages['modelV2'] = SimpleNamespace(frameDropPerc=float('nan'), modelExecutionTime=float('inf'))
  state.models._update_health_data()
  snapshot = state.models.get_health_data()
  assert snapshot['model_drop_perc'] is None
  assert snapshot['model_exec_ms'] is None
  assert snapshot['model_lagging_update_total'] == 0


@pytest.mark.parametrize('started', [True, False, None])
def test_health_observes_onroad_and_car_state_with_missing_model_inputs(cluster_models, started):
  state = cluster_models
  state.updated.update(deviceState=True, carState=True)
  state.messages['deviceState'] = SimpleNamespace() if started is None else SimpleNamespace(started=started)
  state.models._update_health_data()
  state.updated.update(deviceState=False, carState=False)
  state.clock.now += 2.5
  state.models._update_health_data()
  snapshot = state.models.get_health_data()
  assert snapshot['onroad_started'] is started
  assert snapshot['car_state_seen']
  assert snapshot['car_state_age_ms'] == 2500.0
  assert not snapshot['model_seen']
  assert not snapshot['device_motion_seen']
  assert snapshot['model_age_ms'] is snapshot['device_motion_age_ms'] is None
  assert snapshot['model_lagging_update_total'] == snapshot['device_motion_input_error_total'] == 0


def test_health_receive_ages_grow_when_stale_and_refresh_only_updated_service(cluster_models):
  state = cluster_models
  state.updated.update(modelV2=True, deviceMotion=True, carState=True)
  state.messages['modelV2'] = SimpleNamespace(frameDropPerc=0.0, modelExecutionTime=0.030)
  state.messages['deviceMotion'] = SimpleNamespace(inputsOK=True, posenetOK=True)
  state.models._update_health_data()
  snapshot = state.models.get_health_data()
  for field in ('model_age_ms', 'device_motion_age_ms', 'car_state_age_ms'):
    assert snapshot[field] == 0.0

  state.updated.update(modelV2=False, deviceMotion=False, carState=False)
  state.clock.now += 2.25
  state.models._update_health_data()
  snapshot = state.models.get_health_data()
  for field in ('model_age_ms', 'device_motion_age_ms', 'car_state_age_ms'):
    assert snapshot[field] == 2250.0
  state.clock.now += 0.75
  assert state.models.get_health_data()['model_age_ms'] == 3000.0

  state.updated['modelV2'] = True
  state.models._update_health_data()
  snapshot = state.models.get_health_data()
  assert snapshot['model_age_ms'] == 0.0
  assert snapshot['device_motion_age_ms'] == snapshot['car_state_age_ms'] == 3000.0
  assert snapshot['model_seen'] and snapshot['device_motion_seen'] and snapshot['car_state_seen']


def _model_message(path_x):
  return SimpleNamespace(
    position=SimpleNamespace(x=path_x, y=[0.0] * len(path_x), z=[0.0] * len(path_x)),
    laneLines=[], roadEdges=[], roadEdgeStds=[], frameDropPerc=0.0, modelExecutionTime=0.030,
  )


def _car_message(speed, steering):
  return SimpleNamespace(
    vEgo=speed, cruiseState=SimpleNamespace(available=True), gearShifter=0,
    leftBlinker=False, rightBlinker=False, brakePressed=False, gasPressed=False,
    steeringAngleDeg=steering, speedLimit=0.0, speedLimitDistance=0.0,
    schoolZoneActive=False, speedBumpDistance=0.0,
    tpms=SimpleNamespace(fl=35.0, fr=35.0, rl=35.0, rr=35.0), naviLimitSpeed=0.0, ignoreLimitTimer=0.0,
  )


@pytest.mark.parametrize('cluster_models', [False, True], indirect=True)
def test_render_snapshot_tracks_auto_hold_state(cluster_models):
  state = cluster_models
  assert state.models.get_render_data()[1]['autohold_state'] == 0
  state.updated['carState'] = True
  state.messages['controlsState'] = SimpleNamespace(deprecated=SimpleNamespace(vCruise=0.0))
  car_state = state.messages['carState'] = _car_message(0.0, 0.0)
  for hold in (1, 2, 0):
    car_state.autoHold = hold
    state.models._update_once()
    assert state.models.get_render_data()[1]['autohold_state'] == hold


@pytest.mark.parametrize('cluster_models', [False, True], indirect=True)
def test_parked_hud_requires_fresh_gear_and_reports_trip_from_every_valid_update(cluster_models):
  state = cluster_models
  models = state.models
  models._park_weather = Mock()
  weather = {'code': 0, 'temperature_c': 18, 'max_c': 20, 'min_c': 12, 'dust_grade': 1}
  models._park_weather.snapshot.return_value = weather
  state.messages['controlsState'] = SimpleNamespace(deprecated=SimpleNamespace(vCruise=0.0))
  state.messages['gpsLocation'] = SimpleNamespace(hasFix=True, latitude=37.123, longitude=126.987)
  state.updated.update(carState=True, gpsLocation=True)
  models.sm.valid.update(carState=True, gpsLocation=True)
  models.sm.alive['carState'] = True

  def car_update(seconds, gear, speed):
    state.messages['carState'] = _car_message(speed, 0.0)
    state.messages['carState'].gearShifter = gear
    state.clock.now = 100 + seconds
    models.sm.logMonoTime['carState'] = round(state.clock.now * 1e9)
    models._update_once()

  car_update(0.0, 2, 10.0)
  car_update(0.2, 2, 10.0)
  car_update(0.4, 1, 0.0)
  car_update(0.6, 1, 0.0)
  hud = models.get_hud_data()
  assert hud['parked'] and hud['park_weather'] == weather
  assert hud['trip_distance_km'] == pytest.approx(0.003)
  assert hud['trip_duration_s'] == pytest.approx(0.4)
  models._park_weather.snapshot.assert_called_once_with((37.12, 126.99))

  state.clock.now += 1.0
  models._update_once()  # Receiving the same old P sample cannot refresh it.
  assert models.get_hud_data()['parked'] is None
  car_update(1.8, 1, 0.0)
  assert models.get_hud_data()['parked']
  car_update(2.0, 4, 0.0)
  reset = models.get_hud_data()
  assert reset['parked'] is False and reset['park_weather'] is None
  assert reset['reverse']
  car_update(2.1, 0, 0.0)
  assert models.get_hud_data()['parked'] is None
  models.sm.valid['carState'] = False
  car_update(2.2, 1, 0.0)
  assert models.get_hud_data()['parked'] is None


@pytest.mark.parametrize("valid, alive", [(True, False), (False, True)])
@pytest.mark.parametrize('cluster_models', [False, True], indirect=True)
def test_render_clears_stale_or_invalid_radar_leads_and_restores_new_radar(cluster_models, valid, alive):
  state = cluster_models
  state.messages['modelV2'] = _model_message([0.0, 10.0, 20.0])
  state.messages['longitudinalPlan'] = SimpleNamespace(longitudinalPlanSource=0)

  def radar_message(distance):
    return SimpleNamespace(
      leadOne=SimpleNamespace(present=True, dRel=distance, yRel=0.2, vRel=-1.0),
      leadTwo=SimpleNamespace(present=False, dRel=0.0, yRel=0.0, vRel=0.0),
    )

  state.messages['radarState'] = radar_message(20.0)
  state.models.sm.valid.update(modelV2=True, radarState=True)
  state.models.sm.alive.update(modelV2=True, radarState=True)
  state.updated.update(modelV2=True, radarState=True)
  state.models._update_once()
  model_valid, _hud, path = state.models.get_render_data()
  assert model_valid and path['leads'][0]['d_rel'] == 20.0

  # valid still describes the last message after its publisher stops. Fresh
  # model updates must not resurrect that cached radar lead during the outage.
  state.updated['radarState'] = False
  state.models.sm.valid['radarState'] = valid
  state.models.sm.alive['radarState'] = alive
  for _ in range(3):
    state.clock.now += 1.0
    state.models._update_once()
    model_valid, _hud, path = state.models.get_render_data()
    assert model_valid
    assert path['leads'] == []

  state.messages['radarState'] = radar_message(35.0)
  state.models.sm.valid['radarState'] = state.models.sm.alive['radarState'] = True
  state.updated['radarState'] = True
  state.models._update_once()
  model_valid, _hud, path = state.models.get_render_data()
  assert model_valid and path['leads'][0]['d_rel'] == 35.0
  assert path['leads'][0]['present']


@pytest.mark.parametrize('cluster_models', [False, True], indirect=True)
def test_render_hides_stale_path_keeps_fresh_car_hud_and_restores_new_model(cluster_models):
  state = cluster_models
  state.messages['modelV2'] = _model_message([0.0, 10.0, 20.0])
  state.messages['modelV2'].acceleration = SimpleNamespace(x=[1.5, 0.0, -1.5])
  state.messages['modelV2'].frameId = 123
  state.messages['modelV2'].velocity = SimpleNamespace(x=[12.0, 4.0, 0.5])
  state.messages['carState'] = _car_message(10.0, 5.0)
  state.messages['controlsState'] = SimpleNamespace(deprecated=SimpleNamespace(vCruise=0.0))
  state.updated.update(modelV2=True, carState=True)
  state.models.sm.valid['modelV2'] = state.models.sm.alive['modelV2'] = True
  state.models._update_once()
  assert state.models.is_valid()
  valid, _hud, path = state.models.get_render_data()
  assert valid and path['acceleration_x'] == [1.5, 0.0, -1.5]
  assert path['model_frame_id'] == 123
  assert path['velocity_x'] == [12.0, 4.0, 0.5]

  state.clock.now += 1.0
  state.updated['modelV2'] = False
  # SubMaster expires alive while valid still describes the last good message.
  state.models.sm.alive['modelV2'] = False
  state.messages['carState'] = _car_message(12.0, 20.0)
  state.models._update_once()
  assert state.models.model_valid
  assert state.models.sm.valid['modelV2']
  assert not state.models.is_valid()
  valid, hud, path = state.models.get_render_data()
  assert not valid
  assert hud['v_ego'] == 12.0 and hud['steering_angle'] == 20.0
  assert path['path_x'] == [0.0, 10.0, 20.0]
  assert state.models.get_health_data()['car_state_age_ms'] == 0.0
  assert state.models.get_health_data()['model_age_ms'] == 1000.0

  state.clock.now += 50.0
  state.models._update_once()
  assert not state.models.get_render_data()[0]
  assert state.models.get_health_data()['model_age_ms'] == 51000.0

  state.updated['modelV2'] = True
  state.models.sm.alive['modelV2'] = True
  state.messages['modelV2'] = _model_message([0.0, 15.0, 30.0])
  state.models._update_once()
  valid, hud, path = state.models.get_render_data()
  assert valid and state.models.is_valid()
  assert path['path_x'] == [0.0, 15.0, 30.0]
  assert path['acceleration_x'] == []
  assert path['model_frame_id'] is None
  assert path['velocity_x'] == []
  assert hud['v_ego'] == 12.0 and hud['steering_angle'] == 20.0
  assert state.models.get_health_data()['model_age_ms'] == 0.0


@pytest.mark.parametrize('alive,valid,path_x', [
  (False, True, [0.0, 10.0]),
  (True, False, [0.0, 10.0]),
  (True, True, []),
])
@pytest.mark.parametrize('cluster_models', [False, True], indirect=True)
def test_render_requires_live_valid_nonempty_model_and_recovers(cluster_models, alive, valid, path_x):
  state = cluster_models
  state.updated['modelV2'] = True
  state.messages['modelV2'] = _model_message(path_x)
  state.models.sm.alive['modelV2'] = alive
  state.models.sm.valid['modelV2'] = valid
  state.models._update_once()
  assert not state.models.is_valid()
  assert not state.models.get_render_data()[0]

  state.messages['modelV2'] = _model_message([0.0, 20.0])
  state.models.sm.alive['modelV2'] = state.models.sm.valid['modelV2'] = True
  state.models._update_once()
  assert state.models.is_valid()
  assert state.models.get_render_data()[0]


@pytest.mark.parametrize('cluster_models', [True], indirect=True)
def test_deferred_render_coalesces_car_updates_and_reads_latest_without_a_timer(cluster_models):
  state = cluster_models
  derive = Mock(wraps=state.models._update_render_data)
  state.models._update_render_data = derive
  state.messages['controlsState'] = SimpleNamespace(deprecated=SimpleNamespace(vCruise=0.0))
  state.updated['carState'] = True
  for speed in range(10, 15):
    state.messages['carState'] = _car_message(float(speed), float(speed * 2))
    state.models._update_once()
  derive.assert_not_called()
  assert state.models.v_ego == 0.0
  assert state.models.get_health_data()['car_state_seen']
  assert state.models._pending_render_services == {'carState'}

  _valid, hud, _path = state.models.get_render_data()
  assert hud['v_ego'] == 14.0 and hud['steering_angle'] == 28.0
  derive.assert_called_once()
  state.models.get_hud_data()
  state.models.get_path_data()
  state.models.is_valid()
  state.models.get_camera_source_size()
  derive.assert_called_once()
  assert not state.models._pending_render_services


@pytest.mark.parametrize('cluster_models', [False, True], indirect=True)
def test_render_discards_old_lanes_and_rejects_mismatched_path_axes(cluster_models):
  state = cluster_models
  state.updated['modelV2'] = True
  state.models.sm.alive['modelV2'] = state.models.sm.valid['modelV2'] = True
  model = state.messages['modelV2'] = _model_message([1., 2., 3.])
  model.laneLines = [SimpleNamespace(x=[1.], y=[offset], z=[0.]) for offset in (-5., -1., 1., 5.)]
  model.laneLineProbs = [1.] * 4
  state.models._update_once()
  valid, _, original = state.models.get_render_data()
  assert valid and original['left_lane_y'] == [-1.]

  model.laneLines = []
  model.position.z = []
  state.models._update_once()
  valid, _, current = state.models.get_render_data()
  assert not valid and current['path_z'] == original['path_z']
  assert all(not current[key] for key in ('lane_lines', 'lane_line_probs', 'left_lane_x', 'left_lane_y', 'right_lane_x', 'right_lane_y'))
  assert original['left_lane_y'] == [-1.]  # A previously delivered snapshot stays intact.
  model.position.z = [1., 2., 3.]
  state.models._update_once()
  assert state.models.get_render_data()[0]


def test_incomplete_e2e_lead_does_not_discard_the_other_vehicle(cluster_models):
  state = cluster_models
  state.messages['longitudinalPlan'] = SimpleNamespace(longitudinalPlanSource=1)
  state.messages['carState'] = _car_message(12., 0.)
  state.messages['modelV2'] = SimpleNamespace(leadsV3=[
    SimpleNamespace(x=[10.], y=[], v=[12.], prob=0.9),
    SimpleNamespace(x=[18.], y=[1.], v=[11.], prob=0.8),
  ])
  state.models._update_leads()
  assert state.models.leads == [
    {'present': False}, {'present': True, 'd_rel': 18., 'd_camera': 18., 'y_rel': -1., 'v_rel': -1.},
  ]


def test_default_render_derives_each_input_update_for_usb(cluster_models):
  state = cluster_models
  assert not state.models._defer_render_updates
  derive = Mock(wraps=state.models._update_render_data)
  state.models._update_render_data = derive
  state.messages['controlsState'] = SimpleNamespace(deprecated=SimpleNamespace(vCruise=0.0))
  state.updated['carState'] = True
  for speed in range(10, 15):
    state.messages['carState'] = _car_message(float(speed), 0.0)
    state.models._update_once()
    assert state.models.v_ego == float(speed)
  assert derive.call_count == 5
  assert not state.models._pending_render_services


@pytest.mark.parametrize('cluster_models', [True], indirect=True)
@pytest.mark.parametrize('getter', ['get_render_data', 'get_hud_data', 'get_path_data', 'is_valid', 'get_camera_source_size'])
def test_each_render_getter_flushes_infrequent_calibration_params_and_navigation(cluster_models, getter):
  state = cluster_models
  state.module.rot_from_euler.return_value = np.eye(3)
  state.messages['extrinsicsCalibration'] = SimpleNamespace(rpyCalib=[0.0, 0.0, 0.0], height=[1.5])
  state.messages['carParams'] = SimpleNamespace(openpilotLongitudinalControl=True)
  state.messages['naviData'] = SimpleNamespace(active=1, roadLimitSpeed=80.0, camType=20, currentRoadName='School Road')
  state.updated.update(extrinsicsCalibration=True, carParams=True, naviData=True)
  state.models._update_once()
  state.updated.update(dict.fromkeys(state.updated, False))
  for _ in range(5):
    state.models._update_once()
  assert not state.models.longitudinal_control

  getattr(state.models, getter)()
  assert state.models.camera_height == 1.5 and state.models.longitudinal_control
  assert state.models.nav_limit_speed == 80.0 and state.models.school_zone
  assert not state.models._pending_render_services


def test_hud_keeps_the_navigation_source_and_distinguishes_adjacent_left_turns(cluster_models):
  state = cluster_models
  guidance = SimpleNamespace(connected=True, active=True, guidanceValid=True, guidanceAge=0.5, naviType=1, routePoints=25,
                             turnType=12, distance=158, nextTurnType=12, nextDistance=1110, destinationDistance=2356,
                             arrivalTime=1_800_000_570, remainingSeconds=570, unprotectedLeft=True, nextUnprotectedLeft=False,
                             naverGuideHint=0, nextNaverGuideHint=0)
  state.messages["naviTbt"] = guidance
  state.models.sm.logMonoTime["naviTbt"] = int(state.clock.now * 1e9)
  state.models.sm.alive["naviTbt"] = state.models.sm.valid["naviTbt"] = True
  hud = state.models.get_hud_data()
  assert hud["navdy_connected"] and hud["navdy_navi_type"] == 1
  assert (hud["navdy_turn_type"], hud["navdy_next_turn_type"], hud["navdy_next_distance"]) == (1008, 1002, 952)
  assert (hud["navdy_remaining_seconds"], hud["navdy_arrival_time"]) == (570, guidance.arrivalTime)
  guidance.remainingSeconds = -1
  assert "navdy_remaining_seconds" not in state.models.get_hud_data()
  guidance.turnType, guidance.nextTurnType = 118, 118
  guidance.naverGuideHint, guidance.nextNaverGuideHint = 64, 65
  hud = state.models.get_hud_data()
  assert (hud["navdy_turn_type"], hud["navdy_next_turn_type"], hud["navdy_next_distance"]) == (1064, 1065, 952)
  guidance.turnType, guidance.nextTurnType = 12, 12
  guidance.naviType, guidance.remainingSeconds = 0, 570
  hud = state.models.get_hud_data()
  assert (hud["navdy_turn_type"], hud["navdy_next_turn_type"], hud["navdy_next_distance"]) == (12, 12, 952)
  assert hud["navdy_remaining_seconds"] == 570
  assert (guidance.distance, guidance.nextDistance) == (158, 1110)


@pytest.mark.parametrize(("current", "following", "points", "expected"), [
  ((117, 53134, 0), (73, 53363, 0), 972, (117, 53134, 1042, 229)),
  ((151, 9166, 85), (117, 53134, 0), 0, (1085, 9166, 117, 43968)),
  ((117, 1200, 0), (151, 3900, 86), 0, (117, 1200, 1086, 2700)),
  ((151, 35000, 0), (0, -1, 0), 0, (151, 35000, 0, -1)),
])
def test_cluster_follows_phone_facilities_even_with_legacy_route_estimates(cluster_models, current, following, points, expected):
  state = cluster_models
  guidance = SimpleNamespace(connected=True, active=True, guidanceValid=True, guidanceAge=0.1, naviType=1, routePoints=points,
                             turnType=current[0], distance=current[1], naverGuideHint=current[2],
                             nextTurnType=following[0], nextDistance=following[1], nextNaverGuideHint=following[2],
                             destinationDistance=67729, arrivalTime=1_800_000_000, remainingSeconds=2665,
                             unprotectedLeft=False, nextUnprotectedLeft=False, clusterServiceAreaDistance=9166)
  state.messages["naviTbt"] = guidance
  state.models.sm.logMonoTime["naviTbt"] = int(state.clock.now * 1e9)
  state.models.sm.alive["naviTbt"] = state.models.sm.valid["naviTbt"] = True
  hud = state.models.get_hud_data()
  assert (hud["navdy_turn_type"], hud["navdy_distance"], hud["navdy_next_turn_type"], hud["navdy_next_distance"]) == expected
  assert (hud["navdy_destination_distance"], hud["navdy_remaining_seconds"]) == (67729, 2665)
  assert (guidance.turnType, guidance.distance, guidance.nextTurnType, guidance.nextDistance) == (*current[:2], *following[:2])


def _atc_inputs(state):
  car = _car_message(20., 3.)
  vars(car).update(gearShifter=2, canValid=True, buttonEvents=[], blinkerLamp=0, blinkerLever=0,
                   leftBlinkerStalkCount=0, rightBlinkerStalkCount=0, rightLaneLine=10, rightBlindspot=True,
                   rightLongDist=0., rightRearLongDist=0., steeringPressed=False, steeringTorque=0.,
                   steerFaultTemporary=False, steerFaultPermanent=False)
  model = _model_message([0., 20.])
  model.meta = SimpleNamespace(laneChangeState=0, laneChangeDirection=0, laneChangeAvailableRight=False, desire=0)
  model.laneLineProbs = [0.9] * 4
  model.roadEdgeStds = [1., 1.]
  state.messages.update(
    carState=car, modelV2=model, controlsState=SimpleNamespace(deprecated=SimpleNamespace(vCruise=80.)),
    carControl=SimpleNamespace(latActive=True, leftBlinker=False, rightBlinker=False,
                               cruiseControl=SimpleNamespace(cancel=False), hudControl=SimpleNamespace(leadDistanceBars=3)),
    naviTbt=SimpleNamespace(connected=True, active=True, guidanceValid=True, guidanceAge=0., naviType=1, routePoints=25,
                            turnType=1070, distance=160, nextTurnType=12, nextDistance=300, destinationDistance=2400,
                            arrivalTime=1_800_000_570, remainingSeconds=570, unprotectedLeft=False, nextUnprotectedLeft=False,
                            naverGuideHint=0, nextNaverGuideHint=0, sessionId=3, routeEpoch=1, guidanceSeq=1,
                            guidanceMonoTime=int(state.clock.now * 1e9)),
  )
  for service in ("carState", "carControl", "modelV2", "naviTbt"):
    state.updated[service] = state.models.sm.valid[service] = state.models.sm.alive[service] = True
    state.models.sm.logMonoTime[service] = int(state.clock.now * 1e9)


@pytest.mark.parametrize('cluster_models', [False, True], indirect=True)
def test_atc_toggle_is_independent_of_tbt_and_leaves_controls_unchanged(cluster_models):
  state = cluster_models
  models = state.models
  settings = {"ClusterShowTbt": True, "ClusterShowAtc": b"1"}
  models._params.get = settings.get
  _atc_inputs(state)
  models._update_once()
  before = models.get_hud_data()
  assert "atc" not in before
  assert (before["navdy_turn_type"], before["navdy_next_distance"]) == (6, 140)

  settings.update(ClusterShowAtc=True, ClusterShowTbt=False)
  state.clock.now += 0.75
  models._update_once()
  assert "atc" not in models.get_hud_data()
  state.clock.now += 0.25
  _atc_inputs(state)
  original = deepcopy(state.messages)
  models._update_once()
  valid, hud, _ = models.get_render_data()
  assert valid and hud["atc"]["state"] == "blocked" and hud["atc"]["reason"] == REASON.bsd
  assert {k: v for k, v in hud.items() if k.startswith("navdy_")} == {k: v for k, v in before.items() if k.startswith("navdy_")}
  assert not hud["left_blinker"] and not hud["right_blinker"] and hud["lat_active"]
  assert state.messages == original

  settings["ClusterShowAtc"] = False
  state.clock.now += 1.
  models._update_once()
  assert "atc" not in models.get_hud_data()
  assert state.messages == original


@pytest.mark.parametrize('cluster_models', [False, True], indirect=True)
def test_atc_observes_brief_countersteer_between_hud_reads(cluster_models):
  state = cluster_models
  state.models._params.get = {"ClusterShowAtc": True}.get
  _atc_inputs(state)
  state.models._update_once()
  assert state.models.get_hud_data()["atc"]["state"] == "blocked"
  car = state.messages["carState"]
  state.updated.update(naviTbt=False, modelV2=False, carControl=False)
  for pressed in (True, False):
    state.clock.now += 0.02
    state.models.sm.logMonoTime["carState"] = int(state.clock.now * 1e9)
    car.steeringPressed, car.steeringTorque = pressed, float(pressed)
    state.models._update_once()
  _, hud, _ = state.models.get_render_data()
  assert not hud["steering_pressed"]
  assert (hud["atc"]["state"], hud["atc"]["reason"]) == ("canceled", REASON.counter)


@pytest.mark.parametrize('cluster_models', [False, True], indirect=True)
def test_atc_expires_without_polling_and_rejects_invalid_or_replaced_guidance(cluster_models):
  state = cluster_models
  models = state.models
  state.clock.now = 1.
  models._params.get = {"ClusterShowAtc": True}.get
  _atc_inputs(state)
  models._update_once()
  state.clock.now = 1.349
  assert models.get_hud_data()["atc"]["distance"] == 160
  state.clock.now = 1.350
  assert "atc" not in models.get_render_data()[1]
  assert "atc" not in models.get_hud_data()

  _atc_inputs(state)
  nav = state.messages["naviTbt"]
  nav.routeEpoch, nav.guidanceMonoTime = 2, 0
  models._update_once()
  hud = models.get_hud_data()
  assert hud["navdy_guidance_valid"] and hud["navdy_distance"] == 160
  assert hud["atc"]["reason"] == REASON.route and hud["atc"]["distance"] == -1
  nav.turnType, nav.guidanceSeq, nav.guidanceMonoTime = 13, 2, models.sm.logMonoTime["naviTbt"]
  models._update_once()
  assert models.get_hud_data()["atc"]["reason"] == REASON.turn
  for flag in (models.sm.valid, models.sm.alive):
    flag["naviTbt"] = False
    models._update_once()
    assert models.get_hud_data()["atc"]["distance"] == -1
    flag["naviTbt"] = True
    models._update_once()
    assert models.get_hud_data()["atc"]["distance"] == 160


@pytest.mark.parametrize('cluster_models', [True], indirect=True)
def test_deferred_navigation_retains_transient_zone_markers_between_renders(cluster_models):
  state = cluster_models
  state.updated['naviData'] = True
  for marker, expected in ((20, True), (21, False)):
    state.messages['naviData'] = SimpleNamespace(active=1, camType=marker, currentRoadName='School Road')
    state.models._update_once()
    state.messages['naviData'] = SimpleNamespace(active=1, camType=0, currentRoadName='School Road')
    state.models._update_once()
    assert state.models.get_hud_data()['school_zone'] is expected


@pytest.mark.parametrize('cluster_models', [True], indirect=True)
def test_deferred_car_speed_retains_cluster_speed_seen_before_zero(cluster_models):
  state = cluster_models
  state.messages['controlsState'] = SimpleNamespace(deprecated=SimpleNamespace(vCruise=0.0))
  state.updated['carState'] = True
  state.messages['carState'] = _car_message(10.0, 0.0)
  state.messages['carState'].vEgoCluster = 11.0
  state.models._update_once()
  state.messages['carState'] = _car_message(0.1, 0.0)
  state.messages['carState'].vEgoCluster = 0.0
  state.models._update_once()
  assert state.models.get_hud_data()['v_ego'] == 0.0


@pytest.mark.parametrize('cluster_models', [True], indirect=True)
def test_deferred_health_captures_short_faults_without_any_render_request(cluster_models):
  state = cluster_models
  derive = Mock(wraps=state.models._update_render_data)
  state.models._update_render_data = derive
  state.updated.update(modelV2=True, deviceMotion=True, selfdriveState=True)
  for fault in (True, False):
    state.messages['modelV2'] = SimpleNamespace(frameDropPerc=5.4 if fault else 0.0, modelExecutionTime=0.04)
    state.messages['deviceMotion'] = SimpleNamespace(inputsOK=not fault, posenetOK=True)
    state.messages['selfdriveState'] = SimpleNamespace(alertType='modeldLagging/softDisable' if fault else '', personality=0)
    state.models._update_once()
  health = state.models.get_health_data()
  assert health['model_drop_peak_perc'] == 5.4 and health['model_drop_perc'] == 0.0
  assert health['model_lagging_update_total'] == 1
  assert health['device_motion_input_error_total'] == 1
  assert [event['alert_type'] for event in health['diagnostic_events']] == ['modeldLagging/softDisable', '']
  derive.assert_not_called()


@pytest.mark.parametrize('cluster_models', [False, True], indirect=True)
def test_render_retains_last_usable_fields_from_partial_calibration_messages(cluster_models):
  state = cluster_models
  state.module.rot_from_euler.return_value = np.diag([1.0, 2.0, 3.0])
  state.updated['extrinsicsCalibration'] = True
  state.messages['extrinsicsCalibration'] = SimpleNamespace(rpyCalib=[0.0, 0.1, 0.0], height=[1.7])
  state.models._update_once()
  state.messages['extrinsicsCalibration'] = SimpleNamespace(rpyCalib=[], height=[])
  state.models._update_once()
  assert state.models.get_path_data()['camera_height'] == 1.7
  np.testing.assert_array_equal(state.models.view_from_calib, np.diag([1.0, 2.0, 3.0]))


@pytest.mark.parametrize('cluster_models', [False, True], indirect=True)
def test_render_retains_valid_distance_bars_and_later_personality_order(cluster_models):
  state = cluster_models
  state.module.log.SelfdriveState = SimpleNamespace(OpenpilotState=SimpleNamespace(preEnabled=1, overriding=2))
  state.updated['selfdriveState'] = True
  state.messages['selfdriveState'] = SimpleNamespace(enabled=True, engageable=True, state=0, personality=0)
  state.models._update_once()
  state.updated.update(selfdriveState=False, carControl=True)
  state.messages['carControl'] = SimpleNamespace(latActive=True, hudControl=SimpleNamespace(leadDistanceBars=4))
  state.models._update_once()
  state.messages['carControl'] = SimpleNamespace(latActive=True, hudControl=SimpleNamespace(leadDistanceBars=0))
  state.models._update_once()
  assert state.models.get_hud_data()['distance_level'] == 4
  state.updated.update(selfdriveState=True, carControl=False)
  state.messages['selfdriveState'].personality = 1
  state.models._update_once()
  assert state.models.get_hud_data()['distance_level'] == 2


@pytest.mark.parametrize('cluster_models', [True], indirect=True)
def test_deferred_render_flush_and_input_poll_share_one_snapshot_lock(cluster_models):
  state = cluster_models
  state.messages['controlsState'] = SimpleNamespace(deprecated=SimpleNamespace(vCruise=0.0))
  state.models.sm.alive['modelV2'] = state.models.sm.valid['modelV2'] = True
  state.updated.update(carState=True, modelV2=True)
  state.messages.update(carState=_car_message(10.0, 10.0), modelV2=_model_message([10.0]))
  state.models._update_once()
  deriving, release, polling, polled = (threading.Event() for _ in range(4))
  original = state.models._update_render_data
  snapshots = []

  def derive(updated):
    deriving.set()
    assert release.wait(2.0)
    original(updated)

  def poll():
    polling.set()
    with state.models._state_lock:
      state.messages.update(carState=_car_message(20.0, 20.0), modelV2=_model_message([20.0]))
      state.models._update_once()
    polled.set()

  state.models._update_render_data = derive
  renderer = threading.Thread(target=lambda: snapshots.append(state.models.get_render_data()))
  updater = threading.Thread(target=poll)
  renderer.start()
  try:
    assert deriving.wait(2.0)
    updater.start()
    assert polling.wait(2.0)
    assert not polled.wait(0.05)
  finally:
    release.set()
    renderer.join(timeout=2.0)
    if updater.ident is not None:
      updater.join(timeout=2.0)
  assert not renderer.is_alive() and not updater.is_alive() and polled.is_set()
  first, latest = snapshots[0], state.models.get_render_data()
  assert first[1]['v_ego'] == first[2]['path_x'][0] == 10.0
  assert latest[1]['v_ego'] == latest[2]['path_x'][0] == 20.0


def test_process_resources_reads_current_rss_and_native_threads(tmp_path):
  status = tmp_path / 'status'
  status.write_text('Name:\tcluster\nVmRSS:\t20480 kB\nThreads:\t8\n', encoding='ascii')
  assert read_process_resources(status) == (20.0, 8)


def test_process_resources_missing_or_malformed_file_is_safe(tmp_path):
  assert read_process_resources(tmp_path / 'missing') == (None, None)
  status = tmp_path / 'status'
  status.write_text('VmRSS:\tnot-a-number kB\nThreads:\tunknown\n', encoding='ascii')
  assert read_process_resources(status) == (None, None)


def test_process_resources_keeps_valid_fields_independently(tmp_path):
  status = tmp_path / 'status'
  status.write_bytes(b'Name:\t\xff\nVmRSS:\tinvalid kB\nThreads:\t8\n')
  assert read_process_resources(status) == (None, 8)


@pytest.fixture
def metrics_state():
  clock = SimpleNamespace(wall=0.0, cpu=0.0)
  resources = Mock(return_value=(20.0, 8))
  metrics = ClusterRuntimeMetrics(clock=lambda: clock.wall, cpu_clock=lambda: clock.cpu, resources=resources)
  return SimpleNamespace(clock=clock, resources=resources, metrics=metrics)


def test_metrics_measures_interval_cpu_across_cores_without_polling_proc_each_frame(metrics_state):
  state = metrics_state
  for tick in range(100):
    state.clock.wall = tick / 10
    assert state.metrics.sample({}) is None
  state.resources.assert_not_called()
  state.clock.wall, state.clock.cpu = 10.0, 25.0
  line = state.metrics.sample({})
  assert 'cpu_pct=250.0' in line
  assert 'rss_mb=20.0' in line
  assert 'threads=8' in line
  state.resources.assert_called_once()
  state.clock.wall, state.clock.cpu = 20.0, 30.0
  assert 'cpu_pct=50.0' in state.metrics.sample({})


def test_metrics_preserves_brief_health_peaks_and_uses_cumulative_error_deltas(metrics_state):
  state = metrics_state
  state.metrics.sample({
    'model_drop_perc': 4.5, 'model_drop_peak_perc': 6.0,
    'model_lagging_update_total': 3, 'device_motion_input_error_total': 2,
  })
  state.clock.wall = 10.0
  line = state.metrics.sample({
    'model_drop_perc': 0.2, 'model_drop_peak_perc': 0.2,
    'model_lagging_update_total': 3, 'device_motion_input_error_total': 2,
    'device_motion_seen': True, 'device_motion_inputs_ok': True,
  })
  assert 'model_drop_perc=0.2' in line
  assert 'model_drop_max=6.0' in line
  assert 'model_lagging_updates=3' in line
  assert 'locationd_input_error_updates=2' in line
  assert 'inputs_ok=1' in line
  state.clock.wall = 20.0
  line = state.metrics.sample({
    'model_drop_perc': 0.1, 'model_drop_peak_perc': 0.3,
    'model_lagging_update_total': 4, 'device_motion_input_error_total': 2,
  })
  assert 'model_drop_max=0.3' in line
  assert 'model_lagging_updates=1' in line
  assert 'locationd_input_error_updates=0' in line


def test_missing_counter_does_not_count_past_events_again(metrics_state):
  metrics_state.clock.wall = 10
  assert 'comm_issue_logs=5' in metrics_state.metrics.sample({'comm_issue_log_total': 5})
  metrics_state.clock.wall = 20
  assert 'comm_issue_logs=0' in metrics_state.metrics.sample({})
  metrics_state.clock.wall = 30
  assert 'comm_issue_logs=2' in metrics_state.metrics.sample({'comm_issue_log_total': 7})


def test_metrics_unknown_platform_and_unseen_health_do_not_imply_faults(metrics_state):
  state = metrics_state
  state.resources.return_value = (None, None)
  state.clock.wall = 10.0
  line = state.metrics.sample({'device_motion_seen': False, 'device_motion_inputs_ok': None})
  assert 'rss_mb=n/a' in line
  assert 'threads=n/a' in line
  assert 'device_motion_seen=0' in line
  assert 'inputs_ok=n/a' in line
  assert 'locationd_input_error_updates=0' in line
  assert 'onroad_started=n/a' in line
  assert 'car_state_seen=n/a' in line
  assert 'model_age_ms=n/a' in line
  assert 'device_motion_age_ms=n/a' in line
  assert 'car_state_age_ms=n/a' in line


def test_metrics_reports_onroad_missing_inputs_and_later_stale_ages(cluster_models, metrics_state):
  state = cluster_models
  state.updated.update(deviceState=True, carState=True)
  state.messages['deviceState'] = SimpleNamespace(started=True)
  state.models._update_health_data()
  metrics_state.clock.wall = 10.0
  line = metrics_state.metrics.sample(state.models.get_health_data())
  assert 'onroad_started=1' in line
  assert 'car_state_seen=1' in line
  assert 'car_state_age_ms=0.0' in line
  assert 'model_seen=0' in line
  assert 'model_age_ms=n/a' in line
  assert 'device_motion_seen=0' in line
  assert 'device_motion_age_ms=n/a' in line

  state.updated.update(deviceState=True, modelV2=True, deviceMotion=True, carState=False)
  state.messages['deviceState'] = SimpleNamespace(started=False)
  state.messages['modelV2'] = SimpleNamespace(frameDropPerc=0.0, modelExecutionTime=0.028)
  state.messages['deviceMotion'] = SimpleNamespace(inputsOK=True, posenetOK=True)
  state.models._update_health_data()
  state.clock.now += 3.5
  metrics_state.clock.wall = 20.0
  line = metrics_state.metrics.sample(state.models.get_health_data())
  assert 'onroad_started=0' in line
  assert 'model_seen=1' in line
  assert 'device_motion_seen=1' in line
  for field in ('car_state_age_ms', 'model_age_ms', 'device_motion_age_ms'):
    assert f'{field}=3500.0' in line
  assert 'model_lagging_updates=0' in line
  assert 'locationd_input_error_updates=0' in line
