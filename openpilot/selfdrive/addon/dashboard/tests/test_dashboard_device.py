import asyncio
import inspect
import math
import re
import unittest
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

import pytest
from nicegui import Client, core, ui

from openpilot.cereal import log
from openpilot.selfdrive.addon.dashboard import dashboard


def calibration_bytes(rpy, status='calibrated', *, valid=True):
  return log.Event.new_message(valid=valid, extrinsicsCalibration={'calStatus': status, 'rpyCalib': rpy}).to_bytes()


def test_read_device_position_converts_persisted_calibration_to_degrees(monkeypatch):
  payload = calibration_bytes([math.radians(17), math.radians(2), math.radians(-3)])
  params = Mock(get=Mock(return_value=payload))
  monkeypatch.setattr(dashboard, 'params', params)

  assert dashboard._read_device_position() == pytest.approx((2.0, -3.0))
  params.get.assert_called_once_with('CalibrationParams')


@pytest.mark.parametrize('payload', [
  pytest.param(None, id='missing'),
  pytest.param(b'', id='empty'),
  pytest.param(b'corrupt calibration payload', id='corrupt'),
  pytest.param(log.Event.new_message(valid=True, logMessage='wrong cereal union').to_bytes(), id='wrong-union'),
  pytest.param(calibration_bytes([0.0, 0.01, 0.02], valid=False), id='invalid-event'),
  pytest.param(calibration_bytes([0.0, 0.01, 0.02], 'uncalibrated'), id='uncalibrated'),
  pytest.param(calibration_bytes([0.0, 0.01, 0.02], 'recalibrating'), id='recalibrating'),
  pytest.param(calibration_bytes([0.0, 0.01, 0.02], 'invalid'), id='invalid-status'),
  pytest.param(calibration_bytes([0.0, 0.01]), id='short-vector'),
  pytest.param(calibration_bytes([0.0, 0.01, 0.02, 0.03]), id='long-vector'),
  pytest.param(calibration_bytes([math.nan, 0.01, 0.02]), id='nan-roll'),
  pytest.param(calibration_bytes([0.0, -math.inf, 0.02]), id='inf-pitch'),
  pytest.param(calibration_bytes([0.0, 0.01, math.inf]), id='inf-yaw'),
])
def test_read_device_position_rejects_missing_or_unusable_calibration(monkeypatch, payload):
  monkeypatch.setattr(dashboard, 'params', Mock(get=Mock(return_value=payload)))

  assert dashboard._read_device_position() is None


def test_unavailable_calibration_store_allows_relative_mode(monkeypatch):
  monkeypatch.setattr(dashboard, 'params', Mock(get=Mock(side_effect=OSError('read failed'))))
  assert dashboard._read_device_position() is None


def camera_rotation(html):
  assert 'device-camera-posed' in html
  angles = re.search(r'--pitch:\s*([+\-\d.]+)deg;\s*--yaw:\s*([+\-\d.]+)deg', html)
  assert angles is not None
  return float(angles[1]), float(angles[2])


def test_device_orientation_shows_measured_pose_and_when_to_correct_it():
  up_right = dashboard._device_position_html((-1.5, -3.2))
  assert camera_rotation(up_right) == pytest.approx((6.0, 12.8))
  assert '1.5° 위' in up_right and '3.2° 오른쪽' in up_right
  assert '기기를 아래로 기울이기' in up_right and '기기를 왼쪽으로 돌리기' in up_right

  down_left = dashboard._device_position_html((1.5, 3.2))
  assert camera_rotation(down_left) == pytest.approx((-6.0, -12.8))
  assert '1.5° 아래' in down_left and '3.2° 왼쪽' in down_left
  assert '기기를 위로 기울이기' in down_left and '기기를 오른쪽으로 돌리기' in down_left

  centered = dashboard._device_position_html((0.0, 0.0))
  assert camera_rotation(centered) == pytest.approx((0.0, 0.0))
  assert '0.0°' in centered and '기준 방향' in centered
  assert 'Roll' not in centered


def test_device_orientation_clamps_visual_tilt_and_omits_pose_if_unavailable():
  exaggerated = dashboard._device_position_html((-40.0, 100.0))
  assert camera_rotation(exaggerated) == pytest.approx((28.0, -28.0))
  assert '40.0° 위' in exaggerated and '100.0° 왼쪽' in exaggerated

  unavailable = dashboard._device_position_html(None)
  assert 'device-camera-posed' not in unavailable
  assert '표시할 보정 각도가 없습니다.' in unavailable
  assert 'Roll' not in unavailable


def test_live_arrows_use_a_per_axis_tolerance_and_keep_the_measured_values():
  near = dashboard._device_position_html((0.3, -0.2), live=True)
  assert '0.3° 아래' in near and '0.2° 오른쪽' in near
  assert '목표 자세에 근접했습니다.' in near and 'data-turn=' not in near
  outside = dashboard._device_position_html((0.2, -0.4), live=True)
  assert 'data-turn="left"' in outside and 'data-turn="up"' not in outside
  assert '목표 자세에 근접했습니다.' not in outside


async def invoke(callback, *args):
  result = callback(*args)
  if inspect.isawaitable(result):
    await result


class TestDashboardDevice(unittest.IsolatedAsyncioTestCase):
  @contextmanager
  def device_page(self, *, with_calibration=True):
    client = Client(ui.page(f'/test-dashboard-device-{self._testMethodName}'))
    client.tab_id = 'device-test'
    self.addCleanup(client.delete)
    tabs = SimpleNamespace(value='FUNCTIONS', on_value_change=Mock())
    payload = calibration_bytes([0.0, math.radians(-1.5), math.radians(-3.2)])
    values = {'CalibrationParams': payload} if with_calibration else {}
    params = Mock(get=Mock(side_effect=values.get), get_bool=Mock(return_value=False),
                  remove=Mock(side_effect=lambda key: values.pop(key, None)))
    callbacks = {}
    timers = {}
    on_click = ui.button.on_click

    def capture(button, callback):
      callbacks[button.text] = callback
      return on_click(button, callback)

    def capture_timer(interval, callback, *, active=True, **_kwargs):
      handle = Mock(active=active)
      handle.activate.side_effect = lambda: setattr(handle, 'active', True)
      handle.deactivate.side_effect = lambda: setattr(handle, 'active', False)
      timers[interval] = SimpleNamespace(tick=callback, initially_active=active, handle=handle)
      return handle

    with client, patch.object(core, 'loop', asyncio.get_running_loop()), patch.object(dashboard, 'params', params), \
         patch.object(ui, 'timer', side_effect=capture_timer), patch.object(ui, 'notify') as notify, \
         patch.object(ui.button, 'on_click', capture):
      dashboard.render_tab_device(tabs)
      yield SimpleNamespace(
        client=client, tabs=tabs, params=params, values=values, callbacks=callbacks, timers=timers, notify=notify,
        position=next(element for element in client.elements.values()
                      if isinstance(element, ui.html) and element.props.get('id') == 'device-position'),
        cpu=next(element for element in client.elements.values()
                 if isinstance(element, ui.html) and element.props.get('id') == 'device-cpu'),
      )

  async def select_tab(self, page, tab):
    page.tabs.value = tab
    await invoke(page.tabs.on_value_change.call_args.args[0])

  async def test_disconnect_during_mount_start_resumes_only_metrics_after_reconnect(self):
    started, release = asyncio.Event(), asyncio.Event()

    async def delayed_read(callback):
      started.set()
      await release.wait()
      return callback()

    with self.device_page() as page, patch.object(dashboard, 'get_mount_sensor_stream') as open_stream:
      await self.select_tab(page, 'DEVICE')
      with patch.object(dashboard.asyncio, 'to_thread', delayed_read):
        pending_start = asyncio.create_task(invoke(page.callbacks['기준 잡기']))
        await started.wait()
        page.client.tab_id = None
        await invoke(page.client.disconnect_handlers[-1])
        self.assertFalse(page.timers[1.0].handle.active)
        page.client.tab_id = 'device-test'
        await invoke(page.client.connect_handlers[-1])
        release.set()
        await pending_start
      self.assertTrue(page.timers[1.0].handle.active)
      self.assertFalse(page.timers[0.1].handle.active)
      open_stream.assert_not_called()
      page.params.get.reset_mock()
      await invoke(page.timers[1.0].tick)
      page.params.get.assert_called_once_with('CalibrationParams')

  async def test_cpu_load_refreshes_on_device_tab_and_preserves_cpu_ids(self):
    counts = [
      {0: (100, 200), 3: (100, 200), 7: (100, 200)},
      {0: (175, 300), 3: (125, 300), 7: (100, 300)},
      {0: (275, 400), 7: (120, 400)},
      {0: (285, 500), 7: (150, 500)},
      OSError('CPU counters unavailable'),
    ]
    with (self.device_page() as page,
          patch.object(dashboard, 'sys', SimpleNamespace(platform='linux')),
          patch.object(dashboard.LinuxSystemStats, '_read_cpu_times', side_effect=counts) as read_times):
      timer = page.timers[1.0]
      await invoke(timer.tick)
      read_times.assert_not_called()

      await self.select_tab(page, 'DEVICE')
      assert '측정 중' in page.cpu.content
      await invoke(timer.tick)
      assert 'aria-label="CPU 0"' in page.cpu.content and '25.0%' in page.cpu.content
      assert 'aria-label="CPU 3"' in page.cpu.content and '75.0%' in page.cpu.content
      assert 'aria-label="CPU 7"' in page.cpu.content and '100.0%' in page.cpu.content
      assert 'data-load="normal" style="--cpu-usage: 25.0%"' in page.cpu.content
      assert 'data-load="elevated" style="--cpu-usage: 75.0%"' in page.cpu.content
      assert 'data-load="high" style="--cpu-usage: 100.0%"' in page.cpu.content

      await invoke(timer.tick)
      assert 'aria-label="CPU 3"' not in page.cpu.content
      assert 'aria-label="CPU 7"' in page.cpu.content and '80.0%' in page.cpu.content

      await self.select_tab(page, 'FUNCTIONS')
      await invoke(timer.tick)
      assert read_times.call_count == 3
      await self.select_tab(page, 'DEVICE')
      assert '측정 중' in page.cpu.content
      await invoke(timer.tick)
      assert 'CPU 부하 데이터를 읽을 수 없습니다.' in page.cpu.content

  async def test_stop_cancels_the_pending_baseline_read_before_a_new_start(self):
    started, release = asyncio.Event(), asyncio.Event()

    async def delayed_read(callback):
      started.set()
      await release.wait()
      return callback()

    with self.device_page() as page, patch.object(dashboard, 'get_mount_sensor_stream') as open_stream:
      await self.select_tab(page, 'DEVICE')
      with patch.object(dashboard.asyncio, 'to_thread', delayed_read):
        old_start = asyncio.create_task(invoke(page.callbacks['기준 잡기']))
        await started.wait()
        await invoke(page.callbacks['조정 종료'])
        new_start = asyncio.create_task(invoke(page.callbacks['기준 잡기']))
        release.set()
        await asyncio.gather(old_start, new_start)
      open_stream.assert_called_once()
      self.assertTrue(page.timers[0.1].handle.active)

  async def test_reset_queued_before_leaving_cannot_run_on_return(self):
    started, release = asyncio.Event(), asyncio.Event()
    async def delayed_metrics(callback, *args):
      started.set()
      await release.wait()
      return callback(*args)

    with self.device_page() as page:
      await self.select_tab(page, 'DEVICE')
      with patch.object(dashboard.asyncio, 'to_thread', delayed_metrics):
        pending_metrics = asyncio.create_task(invoke(page.timers[1.0].tick))
        await started.wait()
        pending_reset = asyncio.create_task(invoke(page.callbacks['RESET CALIBRATION']))
        await asyncio.sleep(0)  # The reset is now waiting on the metrics read.
        await self.select_tab(page, 'FUNCTIONS')
        await self.select_tab(page, 'DEVICE')
        release.set()
        await asyncio.gather(pending_reset, pending_metrics)
      page.params.remove.assert_not_called()
      page.params.put_bool.assert_not_called()

  async def test_engaged_reset_preserves_calibration(self):
    with self.device_page() as page:
      await self.select_tab(page, 'DEVICE')
      page.params.get_bool.return_value = True
      await invoke(page.callbacks['RESET CALIBRATION'])
      page.params.remove.assert_not_called()
      page.params.put_bool.assert_not_called()
      self.assertIn('device-camera-posed', page.position.content)

  async def test_position_refreshes_only_on_device_tab_and_reset_clears_pose(self):
    with self.device_page() as page:
      saved_timer = page.timers[1.0]
      self.assertFalse(saved_timer.initially_active)
      await invoke(saved_timer.tick)
      page.params.get.assert_not_called()
      self.assertNotIn('device-camera-posed', page.position.content)

      await self.select_tab(page, 'DEVICE')
      saved_timer.handle.activate.assert_called_once()
      page.params.get.assert_called_once_with('CalibrationParams')
      self.assertIn('device-camera-posed', page.position.content)

      await invoke(page.callbacks['RESET CALIBRATION'])
      self.assertEqual(page.params.remove.call_args_list, [call('CalibrationParams'), call('LiveTorqueParameters'),
                                                         call('LiveParametersV2'), call('LiveDelay')])
      page.params.put_bool.assert_called_once_with('OnroadCycleRequested', True, block=True)
      page.notify.assert_called_once()
      self.assertNotIn('device-camera-posed', page.position.content)
      await invoke(saved_timer.tick)
      self.assertNotIn('device-camera-posed', page.position.content)

      await self.select_tab(page, 'FUNCTIONS')
      saved_timer.handle.deactivate.assert_called_once()
      page.params.get.reset_mock()
      await invoke(saved_timer.tick)
      page.params.get.assert_not_called()

  async def test_live_adjustment_uses_saved_snapshot_until_vehicle_movement_or_stop(self):
    batches = [([(timestamp + 1, (0.0, 0.0, -9.81))], [(timestamp + 2, (0.0, 0.0, 0.0))])
               for timestamp in (100, 200, 300, 400)]
    stream = Mock(read=Mock(side_effect=[*batches, RuntimeError('차량이 움직였습니다')]))
    adjustment = Mock(update=Mock(side_effect=[None, (0.0, 0.0), (1.8, 4.9), (3.6, 5.7)]))

    with patch.object(dashboard, 'get_mount_sensor_stream', return_value=stream), \
         patch.object(dashboard, 'MountAdjustment', return_value=adjustment), self.device_page() as page:
      live_timer = page.timers[0.1]
      saved_timer = page.timers[1.0]
      self.assertFalse(live_timer.initially_active)
      await self.select_tab(page, 'DEVICE')
      self.assertEqual(camera_rotation(page.position.content), (6.0, 12.8))
      await invoke(live_timer.tick)
      stream.read.assert_not_called()

      # Pick up a change made since the previous saved orientation refresh.
      page.values['CalibrationParams'] = calibration_bytes([0.0, math.radians(-1.8), math.radians(-4.9)])
      await invoke(page.callbacks['기준 잡기'])
      live_timer.handle.activate.assert_called_once()
      await invoke(live_timer.tick)
      started_ns = stream.read.call_args.kwargs['started_ns']
      self.assertEqual(stream.read.call_args, call(started_ns, started_ns, started_ns=started_ns))
      self.assertEqual(camera_rotation(page.position.content), (7.2, 19.6))
      self.assertNotIn('현재 장착 추정', page.position.content)
      await invoke(live_timer.tick)
      self.assertEqual(stream.read.call_args, call(101, 102, started_ns=started_ns))
      self.assertIn('목표 자세 (0° / 0°)', page.position.content)
      self.assertIn('현재 장착 추정', page.position.content)
      self.assertEqual(camera_rotation(page.position.content), (7.2, 19.6))
      self.assertIn('기기를 아래로 1.8° 기울이세요.', page.position.content)
      self.assertIn('기기를 왼쪽으로 4.9° 돌리세요.', page.position.content)
      saved_title = next(element for element in page.client.elements.values()
                         if isinstance(element, ui.label) and element.text == '저장된 보정값')
      saved_row = saved_title.parent_slot.parent
      self.assertTrue(saved_row.visible)
      saved_angles = next(label for label in saved_row if isinstance(label, ui.label) and label.text.startswith('Pitch'))
      self.assertEqual(saved_angles.text, 'Pitch 1.8° 위 · Yaw 4.9° 오른쪽')

      # The estimate and saved row keep the snapshot when the stored value changes again.
      page.values['CalibrationParams'] = calibration_bytes([0.0, math.radians(1.0), math.radians(-1.0)])
      await invoke(saved_timer.tick)
      self.assertEqual(saved_angles.text, 'Pitch 1.8° 위 · Yaw 4.9° 오른쪽')
      await invoke(live_timer.tick)
      self.assertEqual(camera_rotation(page.position.content), (0.0, 0.0))
      self.assertNotIn('data-turn=', page.position.content)
      self.assertIn('목표 자세에 근접했습니다.', page.position.content)

      await invoke(live_timer.tick)
      self.assertEqual(camera_rotation(page.position.content), (-7.2, -3.2))
      self.assertIn('기기를 위로 1.8° 기울이세요.', page.position.content)
      self.assertIn('기기를 오른쪽으로 0.8° 돌리세요.', page.position.content)
      self.assertEqual(adjustment.update.call_args_list, [call(*batch) for batch in batches])

      await invoke(live_timer.tick)
      self.assertEqual(stream.read.call_args, call(401, 402, started_ns=started_ns))
      live_timer.handle.deactivate.assert_called_once()
      self.assertNotIn('현재 장착 추정', page.position.content)
      self.assertFalse(saved_row.visible)
      await invoke(saved_timer.tick)
      self.assertEqual(camera_rotation(page.position.content), (-4.0, 4.0))
      await invoke(live_timer.tick)
      self.assertEqual(stream.read.call_count, 5)

      await invoke(page.callbacks['기준 잡기'])
      self.assertTrue(live_timer.handle.active)
      await invoke(page.callbacks['조정 종료'])
      self.assertFalse(live_timer.handle.active)
      await invoke(live_timer.tick)
      self.assertEqual(stream.read.call_count, 5)
      page.params.remove.assert_not_called()
      page.params.put.assert_not_called()
      page.params.put_bool.assert_not_called()

  async def test_live_adjustment_without_saved_calibration_shows_only_relative_change(self):
    stream = Mock(read=Mock(return_value=([(101, (0.0, 0.0, -9.81))], [(102, (0.0, 0.0, 0.0))])))
    adjustment = Mock(update=Mock(return_value=(2.0, -3.0)))

    with patch.object(dashboard, 'get_mount_sensor_stream', return_value=stream), \
         patch.object(dashboard, 'MountAdjustment', return_value=adjustment), self.device_page(with_calibration=False) as page:
      await self.select_tab(page, 'DEVICE')
      await invoke(page.callbacks['기준 잡기'])
      await invoke(page.timers[0.1].tick)

      self.assertEqual(camera_rotation(page.position.content), (-8.0, 12.0))
      self.assertIn('시작 자세 대비 변화량', page.position.content)
      self.assertNotIn('목표 자세 (0° / 0°)', page.position.content)
      self.assertNotIn('권장 장착 범위', page.position.content)
      self.assertNotIn('data-turn=', page.position.content)

  async def test_external_reset_removes_absolute_guidance_until_new_reference(self):
    stream = Mock(read=Mock(return_value=([], [])))
    with (patch.object(dashboard, 'get_mount_sensor_stream', return_value=stream),
          patch.object(dashboard, 'MountAdjustment', return_value=Mock(update=Mock(return_value=(0., 0.)))),
          self.device_page() as page):
      await self.select_tab(page, 'DEVICE')
      await invoke(page.callbacks['기준 잡기'])
      await invoke(page.timers[0.1].tick)
      self.assertIn('현재 장착 추정', page.position.content)
      del page.values['CalibrationParams']
      await invoke(page.timers[1.0].tick)
      self.assertFalse(page.timers[0.1].handle.active)
      self.assertNotIn('device-camera-posed', page.position.content)
      await invoke(page.callbacks['기준 잡기'])
      await invoke(page.timers[0.1].tick)
      self.assertIn('현재 변화량', page.position.content)
      self.assertNotIn('data-turn=', page.position.content)

  async def test_live_estimate_rounds_after_combining_saved_angle_and_delta(self):
    with (patch.object(dashboard, 'get_mount_sensor_stream', return_value=Mock(read=Mock(return_value=([], [])))),
          patch.object(dashboard, 'MountAdjustment', return_value=Mock(update=Mock(return_value=(0.049, -0.049)))),
          self.device_page() as page):
      page.values['CalibrationParams'] = calibration_bytes([0., math.radians(0.049), math.radians(-0.049)])
      await self.select_tab(page, 'DEVICE')
      await invoke(page.callbacks['기준 잡기'])
      await invoke(page.timers[0.1].tick)
      self.assertIn('0.1° 아래', page.position.content)
      self.assertIn('0.1° 오른쪽', page.position.content)

  async def test_turning_device_left_cancels_saved_right_offset_on_screen(self):
    def read(after_accel_ns, after_gyro_ns, *, started_ns):
      self.assertEqual(after_accel_ns, after_gyro_ns)
      timestamps = [after_accel_ns + i * 10_000_000 for i in range(1, 11)]
      # Rest for 0.6 s, rotate the camera left by 3.2° over one second, then stop.
      force = [(t, (0., 0., -9.81)) for t in timestamps]
      gyro = [(t, (0., 0., -math.radians(3.2) if 600_000_000 < t - started_ns <= 1_600_000_000 else 0.)) for t in timestamps]
      return force, gyro

    with self.device_page() as page, patch.object(dashboard, 'get_mount_sensor_stream', return_value=Mock(read=read)):
      page.values['CalibrationParams'] = calibration_bytes([0., 0., math.radians(-3.2)])
      await self.select_tab(page, 'DEVICE')
      await invoke(page.callbacks['기준 잡기'])
      for _ in range(6):
        await invoke(page.timers[0.1].tick)
      self.assertIn('기기를 왼쪽으로 3.2° 돌리세요.', page.position.content)
      for _ in range(11):
        await invoke(page.timers[0.1].tick)
      self.assertIn('목표 자세에 근접했습니다.', page.position.content)
      self.assertNotIn('data-turn=', page.position.content)
      self.assertEqual(camera_rotation(page.position.content), (0., 0.))
