import asyncio
import gc
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from unittest.mock import ANY, AsyncMock, Mock, patch

import httpx2
from nicegui import Client, core, ui
from starlette.requests import Request

from openpilot.common.testing import mutable_stub, stub
from openpilot.selfdrive.addon.dashboard import dashboard
from openpilot.selfdrive.navigation.offline_job import MapStatus


def select_toggle_group(client, name):
  next(e for e in client.elements.values() if isinstance(e, ui.toggle)).set_value(name)


class TestDashboardHelpers(unittest.TestCase):
  def test_script_arguments_and_environment(self):
    args = ['a path with spaces', 'literal;argument']
    self.assertEqual(dashboard._script_command('/tmp/test.sh', args), ['bash', '/tmp/test.sh', *args])
    self.assertEqual(dashboard._script_command('/tmp/test.py'), [sys.executable, '/tmp/test.py'])
    with patch.dict(os.environ, {'TMUX': 'session', 'TMUX_PANE': 'pane', 'KEEP_ME': 'yes'}):
      env = dashboard._subprocess_env()
      self.assertNotIn('TMUX', env)
      self.assertNotIn('TMUX_PANE', env)
      self.assertEqual(env['KEEP_ME'], 'yes')
      self.assertIn('TMUX', os.environ)

  def test_param_text_handles_bytes_and_missing_values(self):
    with patch.object(dashboard, 'params') as params:
      for value, expected in ((b'HYUNDAI', 'HYUNDAI'), ('GENESIS', 'GENESIS'), (None, 'default'), (b'', 'default')):
        params.get.return_value = value
        self.assertEqual(dashboard.get_param_text('key', 'default'), expected)

  def test_params_factory_uses_memory_fallback_when_native_module_is_unavailable(self):
    with patch.dict(sys.modules, {'openpilot.common.params': None}):
      params = dashboard._create_params()
    self.assertIsInstance(params, dashboard.MockParams)
    params.put('SelectedManufacturer', 'HYUNDAI')
    self.assertEqual(params.get('SelectedManufacturer'), 'HYUNDAI')

  def test_params_factory_preserves_the_native_backend(self):
    backend = Mock()
    constructor = Mock(return_value=backend)
    with patch.dict(sys.modules, {'openpilot.common.params': stub(Params=constructor)}):
      self.assertIs(dashboard._create_params(), backend)
    constructor.assert_called_once_with()

  def test_memory_params_support_dashboard_settings_and_blocking_writes(self):
    params = dashboard.MockParams()
    self.assertIsNone(params.get('SelectedCar'))
    self.assertFalse(params.get_bool('ClusterEnable'))
    for block in (False, True):
      with self.subTest(block=block):
        params.put('SelectedCar', 'test car', block=block)
        params.put_bool('ClusterEnable', True, block=block)
        self.assertEqual(params.get('SelectedCar'), 'test car')
        self.assertTrue(params.get_bool('ClusterEnable'))
        params.put('SelectedCar', 'updated car', block)
        params.put_bool('ClusterEnable', False, block)
        self.assertEqual(params.get('SelectedCar'), 'updated car')
        self.assertFalse(params.get_bool('ClusterEnable'))
        params.remove('SelectedCar')
        self.assertIsNone(params.get('SelectedCar'))
        params.remove('SelectedCar')

  def test_error_summary_prefers_curl_error(self):
    self.assertEqual(dashboard._get_error_summary('progress\rcurl: (7) connection refused\nmore progress'), 'curl: (7) connection refused')
    self.assertEqual(dashboard._get_error_summary('starting\nERROR: upload failed'), 'ERROR: upload failed')
    git_error = 'fatal: unable to access https://github.com/example/repo.git: Could not resolve host: github.com'
    self.assertEqual(dashboard._get_error_summary(f'{git_error}\nCommit check failed: remote lookup failed; check Git error above.'), git_error)
    self.assertEqual(dashboard._get_error_summary(''), 'Unknown error')

  def test_port_recovery_only_stops_the_dashboard_listener(self):
    with tempfile.TemporaryDirectory() as tmp:
      proc = Path(tmp)
      (proc / 'net').mkdir()
      (proc / 'net/tcp').write_text(f'header\n0: 00000000:{dashboard.SERVER.port:04X} peer 0A 0 0 0 0 0 17\n')
      owner = proc / '1234'
      (owner / 'fd').mkdir(parents=True)
      (owner / 'fd/9').touch()
      script = owner / 'cwd/dashboard.py'
      for argv, matches in ((['python3', 'dashboard.py'], True),
                            (['python3', '-m', 'openpilot.selfdrive.addon.dashboard'], True),
                            (['python3', '-m', 'openpilot.selfdrive.addon.dashboard.dashboard'], True),
                            (['python3', 'other/dashboard.py'], False), (['python3', '-m', 'http.server'], False)):
        (owner / 'cmdline').write_bytes(b'\0'.join(os.fsencode(arg) for arg in argv) + b'\0')
        with self.subTest(argv=argv), patch.object(dashboard, '__file__', str(script)), \
             patch.object(dashboard, '_dashboard_port_available', side_effect=[False, True]), \
             patch.object(os, 'readlink', return_value='socket:[17]'), patch.object(os, 'kill') as kill, \
             patch.object(dashboard.signal, 'SIGKILL', 9, create=True):
          if matches:
            dashboard._prepare_dashboard_port(proc)
            kill.assert_called_once_with(1234, 9)
          else:
            with self.assertRaisesRegex(RuntimeError, '1234'):
              dashboard._prepare_dashboard_port(proc)
            kill.assert_not_called()

  def test_manufacturer_updates_model_list_and_persisted_selection_together(self):
    params = dashboard.MockParams()
    with tempfile.TemporaryDirectory() as tmp, \
         patch.object(dashboard, 'PATHS', replace(dashboard.PATHS, params=tmp)), patch.object(dashboard, 'params', params):
      root = Path(tmp)
      (root / 'CarList_Hyundai').write_text('Sonata\n')
      (root / 'CarList_Kia').write_text('K5\n')
      params.put('SelectedCar', 'Sonata')
      dashboard._select_manufacturer('HYUNDAI')
      self.assertEqual(params.get('SelectedCar'), 'Sonata')
      dashboard._select_manufacturer('KIA')
      self.assertIsNone(params.get('SelectedCar'))
      self.assertEqual(params.get('SelectedManufacturer'), 'KIA')
      self.assertEqual(dashboard.get_list_from_file(root / 'CarList'), ['K5'])

      params.put('SelectedCar', 'K5')
      with self.assertRaises(ValueError):
        dashboard._select_manufacturer('GENESIS')
      self.assertEqual((params.get('SelectedManufacturer'), params.get('SelectedCar')), ('KIA', 'K5'))
      self.assertEqual(dashboard.get_list_from_file(root / 'CarList'), ['K5'])
      dashboard._select_manufacturer(None)
      self.assertEqual(dashboard.get_list_from_file(root / 'CarList'), ['K5', 'Sonata'])
      self.assertIsNone(params.get('SelectedManufacturer'))
      self.assertIsNone(params.get('SelectedCar'))

  def test_orange_pi_ip_only_shows_for_enabled_network_transport(self):
    params = Mock(get=Mock(return_value=b'network'), get_bool=Mock(return_value=True))
    with patch.object(dashboard, 'params', params), patch.object(dashboard, 'get_connected_pi_ip', return_value='192.168.0.84') as peer:
      self.assertEqual(dashboard.get_orange_pi_status_text(korean=True), 'Orange Pi 연결됨 · IP: 192.168.0.84')
      self.assertEqual(dashboard.get_orange_pi_status_text(korean=False), 'Orange Pi connected · IP: 192.168.0.84')
      peer.return_value = None
      self.assertEqual(dashboard.get_orange_pi_status_text(korean=True), 'Orange Pi 연결 대기 중')
      self.assertEqual(dashboard.get_orange_pi_status_text(korean=False), 'Waiting for Orange Pi to connect')
      peer.reset_mock()
      params.get.return_value = 'usb'
      self.assertIn('Network 모드', dashboard.get_orange_pi_status_text(korean=True))
      self.assertIn('select Network', dashboard.get_orange_pi_status_text(korean=False))
      params.get.return_value = 'network'
      params.get_bool.return_value = False
      self.assertIn('Cluster를 켜고', dashboard.get_orange_pi_status_text(korean=True))
      self.assertIn('Turn on Cluster', dashboard.get_orange_pi_status_text(korean=False))
      peer.assert_not_called()

  def test_toggle_groups_show_only_selected_switches_in_order(self):
    client = Client(ui.page('/test-toggle-groups'))
    self.addCleanup(client.delete)
    params = dashboard.MockParams()
    params.put_bool('ClusterEnable', True)
    params.put('ClusterDisplayTransport', 'network')
    expected = {
      'Default': ['PcmCruise', 'Cruise State Controls', 'CANFD HDA2', 'CameraSCC', 'Radar Track', 'Alpha Longitudinal'],
      'Hardware': ['Cabin Camera Hardware Missing', 'Language (en/ko)'],
      'Cluster': ['Cluster', 'TBT Guidance Display'],
      'Navigation': ['Navigation', 'NOO · N16', 'CANFD SPAS Blinkers', 'Panda SPAS Sync (Experimental)', 'Auto Turn Control'],
    }
    with client, patch.object(dashboard, 'params', params), patch.object(ui, 'timer'), patch.object(dashboard, 'get_connected_pi_ip', return_value=None):
      dashboard.render_tab_toggles()
      group = next(e for e in client.elements.values() if isinstance(e, ui.toggle))
      self.assertEqual(group.options, list(expected))
      self.assertEqual(group.value, 'Default')
      for name, labels in expected.items():
        group.set_value(name)
        self.assertEqual([e.props.get('aria-label') for e in client.elements.values() if isinstance(e, ui.switch)], labels)
        if name != 'Cluster':
          self.assertFalse(any(isinstance(e, ui.select) for e in client.elements.values()))

  def test_language_switch_updates_descriptions_and_keeps_english_toggle_names(self):
    client = Client(ui.page('/test-toggle-languages'))
    self.addCleanup(client.delete)
    params = dashboard.MockParams()
    params.put_bool('ClusterEnable', True)
    params.put('ClusterDisplayTransport', 'network')
    params.put('LanguageSetting', 'main_en')
    with client, patch.object(dashboard, 'params', params), patch.object(ui, 'timer'), patch.object(ui, 'notify'), \
         patch.object(dashboard, 'get_connected_pi_ip', return_value=None):
      dashboard.render_tab_toggles()
      group = next(e for e in client.elements.values() if isinstance(e, ui.toggle))
      for code in ('main_en', 'ko', 'en'):
        korean = code == 'ko'
        if code != 'main_en':
          group.set_value('Hardware')
          language = next(e for e in client.elements.values() if isinstance(e, ui.switch) and e.props['aria-label'] == 'Language (en/ko)')
          language.set_value(korean)
          self.assertEqual(group.value, 'Hardware')
          self.assertEqual(params.get('LanguageSetting'), code)
          self.assertTrue(any(isinstance(e, ui.label) and ('운전자 모니터링' if korean else 'driver monitoring') in e.text
                              for e in client.elements.values()))
        for name, settings in dashboard.SETTINGS.toggle_groups.items():
          group.set_value(name)
          labels = [e.text for e in client.elements.values() if isinstance(e, ui.label)]
          for key, title, en, ko in settings:
            with self.subTest(key=key, korean=korean):
              self.assertNotRegex(title, '[가-힣]')
              self.assertIn(title, labels)
              self.assertNotRegex(en, '[가-힣]')
              self.assertRegex(ko, '[가-힣]')
              self.assertIn(ko if korean else en, labels)
              self.assertNotIn(en if korean else ko, labels)
          if name == 'Cluster':
            self.assertTrue(any(('새 해상도' if korean else 'new resolution') in text for text in labels))
            self.assertTrue(any(('연결 대기' if korean else 'Waiting for Orange Pi') in text for text in labels))
      self.assertEqual(params.data, {'LanguageSetting': 'en', 'ClusterEnable': True, 'ClusterDisplayTransport': 'network'})

  def test_hardware_language_and_cluster_selection_survive_redraw(self):
    client = Client(ui.page('/test-toggle-redraw'))
    self.addCleanup(client.delete)
    params = dashboard.MockParams()
    params.put('LanguageSetting', 'main_ko')
    with client, patch.object(dashboard, 'params', params), patch.object(ui, 'timer'), patch.object(ui, 'notify') as notify:
      dashboard.render_tab_toggles()
      select_toggle_group(client, 'Hardware')
      language = next(e for e in client.elements.values() if isinstance(e, ui.switch) and e.props['aria-label'] == 'Language (en/ko)')
      self.assertTrue(language.value)
      language.set_value(False)
      self.assertEqual(params.get('LanguageSetting'), 'en')
      select_toggle_group(client, 'Cluster')
      cluster = next(e for e in client.elements.values() if isinstance(e, ui.switch))
      cluster.set_value(True)
      self.assertEqual(notify.call_args.args[0], 'Cluster ON')
      self.assertEqual(notify.call_args.kwargs['position'], 'bottom')
      self.assertTrue(params.get_bool('ClusterEnable'))
      self.assertEqual(next(e for e in client.elements.values() if isinstance(e, ui.toggle)).value, 'Cluster')
      self.assertTrue(any(isinstance(e, ui.select) and e.label == 'Cluster display transport' for e in client.elements.values()))
      select_toggle_group(client, 'Hardware')
      language = next(e for e in client.elements.values() if isinstance(e, ui.switch) and e.props['aria-label'] == 'Language (en/ko)')
      self.assertFalse(language.value)
      language.set_value(True)
      self.assertEqual(params.get('LanguageSetting'), 'ko')

  def test_language_switch_updates_camera_drives_and_logs_without_reloading(self):
    client = Client(ui.page('/test-dashboard-button-languages'))
    self.addCleanup(client.delete)
    params = dashboard.MockParams()
    params.put('LanguageSetting', 'main_ko')
    with client, patch.object(dashboard, 'params', params), patch.object(ui, 'timer'), patch.object(ui, 'notify'), \
         patch.object(ui, 'run_javascript'), patch.object(dashboard, 'get_list_from_file', return_value=[]):
      dashboard.main_page()
      select_toggle_group(client, 'Hardware')
      toggles = next(e for e in client.elements.values() if isinstance(e, ui.tab) and e.props['name'] == 'TOGGLES')
      self.assertEqual(toggles.icon, 'toggle_on')
      buttons = [e for e in client.elements.values() if isinstance(e, ui.button) and
                 any(c in e.parent_slot.parent.classes for c in ('camera-controls', 'log-controls'))]
      self.assertIn('btn-camera-web', buttons[0].classes)
      self.assertIn('btn-camera', buttons[1].classes)
      self.assertIn('btn-view', buttons[4].classes)
      drives = next(e for e in client.elements.values() if isinstance(e, ui.html) and 'drives-panel' in e.classes)
      for korean in (True, False, True):
        switch = next(e for e in client.elements.values() if isinstance(e, ui.switch) and e.props['aria-label'] == 'Language (en/ko)')
        switch.set_value(korean)
        expected = (['카메라 보기 (웹)', '카메라 보기 (장치)', '중지', '주행 데이터 업로드', '보기', '업로드'] if korean else
                    ['CAMERA VIEW (WEB)', 'CAMERA VIEW (DEVICE)', 'STOP', 'ROUTE UPLOAD', 'VIEW', 'UPLOAD'])
        self.assertEqual([button.text for button in buttons], expected)
        self.assertIn('lang="ko"' if korean else 'lang="en"', drives.content)
        for label in (['새로고침', '재생', '중지'] if korean else ['REFRESH', 'PLAY', 'STOP']):
          self.assertIn(f'>{label}</button>', drives.content)

  def test_orange_pi_label_updates_after_reconnect_and_disconnect(self):
    client = Client(ui.page('/test-orange-pi-status'))
    self.addCleanup(client.delete)
    params = Mock(get=Mock(side_effect={'ClusterDisplayTransport': b'network', 'LanguageSetting': b'main_ko'}.get),
                  get_bool=Mock(side_effect=lambda key: key == 'ClusterEnable'))
    with client, patch.object(dashboard, 'params', params), patch.object(ui, 'timer') as timer, \
         patch.object(dashboard, 'get_connected_pi_ip', return_value='192.168.0.84') as peer:
      tabs = mutable_stub(value='FUNCTIONS')
      dashboard.render_tab_toggles(tabs)
      timer.assert_not_called()
      select_toggle_group(client, 'Cluster')
      label = next(element for element in client.elements.values() if isinstance(element, ui.label) and 'IP: 192.168.0.84' in element.text)
      interval, refresh = timer.call_args.args
      self.assertEqual(interval, 1.0)
      peer.reset_mock()
      refresh()
      peer.assert_not_called()
      tabs.value = 'TOGGLES'
      peer.return_value = '192.168.0.90'
      refresh()
      self.assertEqual(label.text, 'Orange Pi 연결됨 · IP: 192.168.0.90')
      peer.return_value = None
      refresh()
      self.assertEqual(label.text, 'Orange Pi 연결 대기 중')


  def test_cluster_exposes_transport_with_h264_description_and_no_codec_selector(self):
    for enabled, transport in ((True, 'usb'), (True, 'network'), (False, 'network')):
      with self.subTest(enabled=enabled, transport=transport):
        client = Client(ui.page(f'/test-cluster-transport-{enabled}-{transport}'))
        self.addCleanup(client.delete)
        params = Mock(get=Mock(side_effect={'ClusterDisplayTransport': transport}.get),
                      get_bool=Mock(side_effect=lambda key, on=enabled: on and key == 'ClusterEnable'))
        with client, patch.object(dashboard, 'params', params), patch.object(ui, 'timer'), \
             patch.object(dashboard, 'get_connected_pi_ip', return_value=None):
          dashboard.render_tab_toggles()
          select_toggle_group(client, 'Cluster')
          selects = [element for element in client.elements.values() if isinstance(element, ui.select)]
          self.assertFalse(any('codec' in (element.label or '').lower() for element in selects))
          monitors = [element for element in selects if element.label == 'HDMI monitor']
          self.assertEqual(len(monitors), int(enabled and transport == 'network'))
          switches = {e.props['aria-label']: e for e in client.elements.values() if isinstance(e, ui.switch)}
          self.assertEqual(list(switches), ['Cluster', 'TBT Guidance Display'])
          self.assertTrue(switches['TBT Guidance Display'].value)
          if monitors:
            self.assertGreater(switches['TBT Guidance Display'].id, monitors[0].id)
            self.assertEqual(monitors[0].value, '1920x480')
            self.assertEqual(monitors[0].options,
                             {'1920x480': '8.8″ · 1920×480', '1920x720': '10.3″ · 1920×720'})
          if enabled:
            control = next(element for element in selects if element.label == 'Cluster display transport')
            self.assertEqual(control.value, transport)
            self.assertTrue(any(isinstance(element, ui.label) and 'H.264 video' in element.text
                                for element in client.elements.values()))
          params.put.assert_not_called()

  def test_blinker_and_network_tbt_toggles_write_their_own_persistent_params(self):
    client = Client(ui.page('/test-blinker-tbt-toggles'))
    self.addCleanup(client.delete)
    params = dashboard.MockParams()
    params.put_bool('ClusterEnable', True)
    params.put('ClusterDisplayTransport', 'network')
    with client, patch.object(dashboard, 'params', params), patch.object(ui, 'timer'), patch.object(ui, 'notify'):
      dashboard.render_tab_toggles()
      select_toggle_group(client, 'Cluster')
      switches = {e.props['aria-label']: e for e in client.elements.values() if isinstance(e, ui.switch)}
      tbt = switches['TBT Guidance Display']
      self.assertFalse(params.get_bool('CanfdBlinkerControl'))
      self.assertTrue(tbt.value)
      tbt.set_value(False)
      select_toggle_group(client, 'Navigation')
      blinker = next(e for e in client.elements.values() if isinstance(e, ui.switch) and e.props.get('aria-label') == 'CANFD SPAS Blinkers')
      self.assertFalse(blinker.value)
      blinker.set_value(True)
      self.assertTrue(params.get_bool('CanfdBlinkerControl'))
      sync = next(e for e in client.elements.values() if isinstance(e, ui.switch) and e.props.get('aria-label') == 'Panda SPAS Sync (Experimental)')
      self.assertFalse(sync.value)
      sync.set_value(True)
      self.assertTrue(params.get_bool('CanfdBlinkerSync'))
      self.assertTrue(params.get_bool('CanfdBlinkerControl'))
      self.assertFalse(params.get_bool('ClusterShowTbt'))

  def test_n16_readiness_only_for_requested_navigation(self):
    params = dashboard.MockParams()
    with patch.object(dashboard, 'params', params):
      params.put('NavModelPrepState', 'compiling:65')
      params.put_bool('NavModelEnabled', False)
      self.assertEqual(dashboard.nav_preparation_text(True), "")
      params.put_bool('NavigationEnabled', True)
      self.assertIn("2/4 tinygrad 빌드 · 65초", dashboard.nav_preparation_text(True))
      self.assertIn("65s", dashboard.nav_preparation_text(False))
      params.put('NavModelPrepState', 'source_invalid')
      self.assertIn("Git LFS", dashboard.nav_preparation_text(False))
      params.put('NavModelPrepState', 'ready')
      self.assertIn("로드 완료", dashboard.nav_preparation_text(True))

  def test_navigation_toggles_are_editable_onroad_and_reload_independent_settings(self):
    params = dashboard.MockParams()
    params.put_bool('IsOffroad', False)
    toggles = {'Navigation': 'NavigationEnabled', 'NOO · N16': 'NavModelEnabled', 'Auto Turn Control': 'AutoTurnControl'}
    for saved in (False, True):
      client = Client(ui.page(f'/test-navigation-toggles-{saved}'))
      self.addCleanup(client.delete)
      with client, patch.object(dashboard, 'params', params), patch.object(ui, 'timer'), patch.object(ui, 'notify'):
        dashboard.render_tab_toggles()
        select_toggle_group(client, 'Navigation')
        switches = {e.props.get('aria-label'): e for e in client.elements.values() if isinstance(e, ui.switch)}
        for label, key in toggles.items():
          switch = switches[label]
          self.assertTrue(switch.enabled)
          self.assertEqual(switch.value, saved)
          switch.set_value(not saved)
          self.assertEqual(params.get_bool(key), not saved)
        self.assertFalse(params.get_bool('CanfdBlinkerControl'))

  def test_offline_map_actions_work_onroad_without_changing_navigation(self):
    client = Client(ui.page('/test-korea-map-actions'))
    self.addCleanup(client.delete)
    params = dashboard.MockParams()
    params.put('LanguageSetting', 'main_ko')
    params.put_bool('IsOffroad', False)
    saved = params.data.copy()

    def click(button):
      next(listener for listener in button._event_listeners.values() if listener.type == 'click').handler(None)

    with client, patch.object(dashboard, 'params', params), patch.object(dashboard, 'MAP_JOB') as job, patch.object(ui, 'timer') as timer:
      job.status.return_value = MapStatus()
      dashboard.render_tab_toggles()
      job.status.assert_not_called()
      select_toggle_group(client, 'Navigation')
      refresh = timer.call_args.args[1]
      start = next(e for e in client.elements.values() if isinstance(e, ui.button) and e.text == '다운로드')
      cancel = next(e for e in client.elements.values() if isinstance(e, ui.button) and e.text == '취소')
      progress = next(e for e in client.elements.values() if isinstance(e, ui.linear_progress))
      notice = next(e for e in client.elements.values() if 'nav-map-status' in e.classes)
      self.assertTrue(start.visible and start.enabled)
      self.assertFalse(cancel.visible or progress.visible or notice.visible)
      self.assertTrue(any(isinstance(e, ui.label) and '254–483 MB' in e.text for e in client.elements.values()))
      self.assertTrue(any(isinstance(e, ui.link) and 'openstreetmap.org/copyright' in e.props['href'] for e in client.elements.values()))
      self.assertTrue(any(isinstance(e, ui.link) and 'data.bbbike.org' in e.props['href'] for e in client.elements.values()))

      job.status.return_value = MapStatus('checking')
      click(start)
      job.start.assert_called_once()
      self.assertTrue(cancel.visible and cancel.enabled)
      self.assertFalse(start.visible or start.enabled)
      click(start)
      job.start.assert_called_once()
      job.status.return_value = MapStatus('downloading', 42, backup=True)
      refresh()
      self.assertTrue(progress.visible)
      self.assertEqual(progress.value, 0.42)
      self.assertIn('42%', notice.text)
      self.assertIn('BBBike', notice.text)
      job.status.return_value = MapStatus('current', version='2026-12-21', backup=True)
      refresh()
      self.assertIn('유지', notice.text)
      self.assertEqual(start.text, '업데이트')
      self.assertTrue(start.enabled)
      job.status.return_value = MapStatus('error', error='forbidden', backup=True)
      refresh()
      self.assertIn('HTTP 403', notice.text)
      self.assertEqual(notice.props['data-state'], 'error')
      job.status.return_value = MapStatus('verifying', 100)
      refresh()
      self.assertIn('검증', notice.text)
      job.status.return_value = MapStatus('cancelling')
      click(cancel)
      job.cancel.assert_called_once()
      self.assertFalse(cancel.enabled)
      job.status.return_value = MapStatus('error', error='cancelled')
      refresh()
      self.assertEqual(start.text, '재시도')
      self.assertTrue(start.visible and start.enabled)
      self.assertFalse(cancel.visible or progress.visible)
      click(start)
      self.assertEqual(job.start.call_count, 2)
      self.assertEqual(params.data, saved)

  def test_offline_map_shows_shared_progress_and_installed_version_on_return(self):
    client = Client(ui.page('/test-korea-map-status'))
    self.addCleanup(client.delete)
    params = dashboard.MockParams()
    params.put_bool('IsOffroad', True)
    tabs = mutable_stub(value='TOGGLES')
    with client, patch.object(dashboard, 'params', params), patch.object(dashboard, 'MAP_JOB') as job, patch.object(ui, 'timer') as timer:
      job.status.return_value = MapStatus('downloading', 63)
      dashboard.render_tab_toggles(tabs)
      select_toggle_group(client, 'Navigation')
      self.assertTrue(any(isinstance(e, ui.label) and 'Downloading · 63%' in e.text for e in client.elements.values()))
      refresh = timer.call_args.args[1]
      job.status.reset_mock()
      params.put_bool('IsOffroad', False)
      tabs.value = 'DEVICE'
      refresh()
      tabs.value = 'TOGGLES'
      select_toggle_group(client, 'Hardware')
      refresh()
      job.status.assert_not_called()
      job.status.return_value = MapStatus('installed', 100, '2026-12-25')
      select_toggle_group(client, 'Navigation')
      self.assertTrue(any(isinstance(e, ui.label) and '2026-12-25' in e.text for e in client.elements.values()))
      self.assertTrue(any(isinstance(e, ui.button) and e.visible and e.enabled and e.text == 'Update' for e in client.elements.values()))
      job.status.return_value = MapStatus('error', version='2026-12-25', error='storage')
      timer.call_args.args[1]()
      self.assertTrue(any(isinstance(e, ui.label) and 'storage' in e.text for e in client.elements.values()))
      self.assertTrue(any(isinstance(e, ui.button) and e.visible and e.enabled and e.text == 'Retry' for e in client.elements.values()))
      job.start.assert_not_called()
      job.cancel.assert_not_called()

  def test_transport_change_persists_and_reports_restart(self):
    async def exercise():
      client = Client(ui.page('/test-cluster-transport-change'))
      self.addCleanup(client.delete)
      values = {'ClusterDisplayTransport': 'usb'}
      params = Mock(get=Mock(side_effect=values.get), get_bool=Mock(side_effect=lambda key: key == 'ClusterEnable'))
      params.put.side_effect = lambda key, value, **_kwargs: values.__setitem__(key, value)
      with client, patch.object(core, 'loop', asyncio.get_running_loop()), patch.object(dashboard, 'params', params), \
           patch.object(ui, 'timer'), patch.object(ui, 'notify') as notify, patch.object(dashboard, 'get_connected_pi_ip', return_value=None):
        dashboard.render_tab_toggles()
        select_toggle_group(client, 'Cluster')
        select = next(element for element in client.elements.values()
                      if isinstance(element, ui.select) and element.label == 'Cluster display transport')
        select.set_value('network')
        await asyncio.sleep(0)
        params.put.assert_called_once_with('ClusterDisplayTransport', 'network', block=True)
        self.assertIn('Cluster restarting', notify.call_args.args[0])
        self.assertFalse(any(isinstance(element, ui.select) and 'codec' in (element.label or '').lower()
                             for element in client.elements.values()))
    asyncio.run(exercise())

  def test_hdmi_monitor_uses_saved_profile_and_falls_back_for_stale_values(self):
    for stored, expected in ((b'1920x720', '1920x720'), ('1920x480', '1920x480'), (None, '1920x480'), ('removed', '1920x480')):
      with self.subTest(stored=stored):
        client = Client(ui.page(f'/test-hdmi-profile-{expected}-{stored}'))
        self.addCleanup(client.delete)
        values = {'ClusterDisplayTransport': 'network', 'ClusterHdmiProfile': stored}
        params = Mock(get=Mock(side_effect=values.get), get_bool=Mock(side_effect=lambda key: key == 'ClusterEnable'))
        with client, patch.object(dashboard, 'params', params), patch.object(ui, 'timer'), \
             patch.object(dashboard, 'get_connected_pi_ip', return_value=None):
          dashboard.render_tab_toggles()
          select_toggle_group(client, 'Cluster')
          select = next(element for element in client.elements.values()
                        if isinstance(element, ui.select) and element.label == 'HDMI monitor')
          self.assertEqual(select.value, expected)
          params.put.assert_not_called()

  def test_hdmi_monitor_change_persists_and_reports_restart(self):
    async def exercise():
      client = Client(ui.page('/test-hdmi-profile-change'))
      self.addCleanup(client.delete)
      values = {'ClusterDisplayTransport': 'network'}
      params = Mock(get=Mock(side_effect=values.get), get_bool=Mock(side_effect=lambda key: key == 'ClusterEnable'))
      params.put.side_effect = lambda key, value, **_kwargs: values.__setitem__(key, value)
      with client, patch.object(core, 'loop', asyncio.get_running_loop()), patch.object(dashboard, 'params', params), \
           patch.object(ui, 'timer'), patch.object(ui, 'notify') as notify, patch.object(dashboard, 'get_connected_pi_ip', return_value=None):
        dashboard.render_tab_toggles()
        select_toggle_group(client, 'Cluster')
        select = next(element for element in client.elements.values()
                      if isinstance(element, ui.select) and element.label == 'HDMI monitor')
        select.set_value('1920x720')
        await asyncio.sleep(0)
        params.put.assert_called_once_with('ClusterHdmiProfile', '1920x720', block=True)
        self.assertIn('Cluster restarting', notify.call_args.args[0])
        refreshed = next(element for element in client.elements.values()
                         if isinstance(element, ui.select) and element.label == 'HDMI monitor')
        self.assertEqual(refreshed.value, '1920x720')
        params.put.reset_mock()
        notify.reset_mock()
        for invalid in (None, '1920x1080'):
          refreshed.set_value(invalid)
          await asyncio.sleep(0)
        refreshed.set_value('1920x720')
        await asyncio.sleep(0)
        params.put.assert_not_called()
        notify.assert_not_called()
    asyncio.run(exercise())

  def test_routes_ignore_invalid_names_and_sort_segments_numerically(self):
    with tempfile.TemporaryDirectory() as tmp:
      root = Path(tmp)
      for name in ('old--route--10', 'old--route--2', 'new--route--0', 'boot', 'invalid--name', 'bad--route--tail'):
        path = root / name
        path.mkdir()
        timestamp = 20 if name.startswith('new') else 10
        os.utime(path, (timestamp, timestamp))
      (root / 'file--route--0').touch()
      routes = dashboard.get_routes(root)
      self.assertEqual([route.name for route in routes], ['new--route', 'old--route'])
      self.assertEqual([path.name for path in routes[1].paths], ['old--route--2', 'old--route--10'])
      self.assertEqual(dashboard.get_routes(root / 'missing'), [])

  def test_camera_tab_keeps_three_panels_and_connects_web_device_and_stop_buttons(self):
    client = Client(ui.page('/test-dashboard-camera'))
    self.addCleanup(client.delete)
    with client, patch.object(dashboard, 'params') as params, patch.object(ui, 'run_javascript') as javascript, \
         patch.object(ui, 'notify'):
      tabs = ui.tabs(value='CAMERA')
      dashboard.render_tab_camera(tabs)
      params.put_bool.assert_not_called()
      javascript.assert_not_called()
      self.assertFalse(any(isinstance(element, ui.select) for element in client.elements.values()))
      buttons = {element.text: element for element in client.elements.values() if isinstance(element, ui.button)}
      self.assertEqual(list(buttons), ['CAMERA VIEW (WEB)', 'CAMERA VIEW (DEVICE)', 'STOP'])
      panels = next(element for element in client.elements.values() if isinstance(element, ui.html) and '<video' in element.content)
      content = panels.content
      self.assertEqual(content.count('<video'), 3)
      for camera in ('road', 'driver', 'wideRoad'):
        self.assertIn(f'id="dashboard-camera-{camera}-video"', content)
        self.assertIn(f'id="dashboard-camera-{camera}-status"', content)

      def click(text):
        listener = next(listener for listener in buttons[text]._event_listeners.values() if listener.type == 'click')
        listener.handler(None)

      click('CAMERA VIEW (WEB)')
      javascript.assert_called_once_with(dashboard._camera_start_javascript())
      params.put_bool.assert_not_called()
      click('CAMERA VIEW (DEVICE)')
      params.put_bool.assert_called_once_with('CameraPreview', True, block=True)
      params.put_bool.reset_mock()
      javascript.reset_mock()
      click('STOP')
      params.put_bool.assert_called_once_with('CameraPreview', False, block=True)
      javascript.assert_called_once_with(dashboard.CAMERA.stop_javascript)
      self.assertEqual(panels.content, content)

      javascript.reset_mock()
      params.put_bool.reset_mock()
      tabs.set_value('DEVICE')
      javascript.assert_called_once_with(dashboard.CAMERA.stop_javascript)
      tabs.set_value('DRIVES')
      tabs.set_value('CAMERA')
      javascript.assert_called_once()
      params.put_bool.assert_not_called()


class TestDashboardCameraSignaling(unittest.TestCase):
  def setUp(self):
    self.session = Mock()
    self.session.get.return_value.ok = True
    self.session.post.return_value.ok = True
    self.session.post.return_value.json.return_value = {'sdp': 'answer-sdp', 'type': 'answer'}
    self.session.__enter__ = Mock(return_value=self.session)
    self.session.__exit__ = Mock(return_value=False)
    self.params = Mock()
    self.params.get_bool.return_value = True
    self.session_patch = patch.object(dashboard.requests, 'Session', return_value=self.session)
    self.params_patch = patch.object(dashboard, 'params', self.params)
    self.session_patch.start()
    self.params_patch.start()
    self.addCleanup(self.session_patch.stop)
    self.addCleanup(self.params_patch.stop)

  def test_offroad_start_uses_loopback_and_video_only_payload(self):
    cameras = ['road', 'driver', 'wideRoad']
    self.assertEqual(dashboard._request_camera_stream(cameras, 'v=0\r\n'), (200, {'sdp': 'answer-sdp', 'type': 'answer'}))
    self.params.put_bool.assert_called_once_with('IsLiveStreaming', True)
    self.assertFalse(self.session.trust_env)
    self.session.get.assert_called_once_with('http://127.0.0.1:5001/schema', timeout=1)
    self.session.post.assert_called_once_with('http://127.0.0.1:5001/stream', json={
      'sdp': 'v=0\r\n', 'cameras': cameras, 'enabled': True, 'bridge_services_in': [], 'bridge_services_out': [],
    }, timeout=(2, 35))

  def test_onroad_start_does_not_change_livestream_parameter(self):
    self.params.get_bool.return_value = False
    dashboard._request_camera_stream(['road'], 'v=0\r\n')
    self.params.put_bool.assert_not_called()

  def test_waits_for_manager_start_then_posts_offer(self):
    self.session.get.side_effect = [dashboard.requests.ConnectionError(), dashboard.requests.Timeout(), Mock(ok=True)]
    with patch.object(dashboard.time, 'sleep') as sleep:
      self.assertEqual(dashboard._request_camera_stream(['driver'], 'v=0')[0], 200)
    self.assertEqual(sleep.call_count, 2)
    self.assertEqual(self.session.post.call_count, 1)

  def test_service_start_has_bounded_failure(self):
    self.session.get.side_effect = dashboard.requests.ConnectionError('private transport detail')
    with patch.object(dashboard.time, 'monotonic', side_effect=[0, 11]):
      status, result = dashboard._request_camera_stream(['road'], 'v=0')
    self.assertEqual(status, 503)
    self.assertNotIn('private transport detail', result['error'])
    self.session.post.assert_not_called()

  def test_negotiation_errors_are_reported_and_invalid_answer_is_rejected(self):
    for error, expected in ((dashboard.requests.Timeout(), 504), (dashboard.requests.ConnectionError(), 502),
                            (dashboard.requests.exceptions.ChunkedEncodingError(), 502), (ValueError(), 502)):
      with self.subTest(error=error):
        self.session.post.side_effect = error
        self.assertEqual(dashboard._request_camera_stream(['road'], 'v=0')[0], expected)
    self.session.post.side_effect = None
    self.session.post.return_value.ok = False
    self.session.post.return_value.status_code = 500
    self.assertEqual(dashboard._request_camera_stream(['road'], 'v=0')[0], 502)
    self.session.post.return_value.ok = True
    self.session.post.return_value.json.return_value = {'error': 'busy'}
    self.assertEqual(dashboard._request_camera_stream(['road'], 'v=0')[0], 502)


class TestDashboardCameraProxy(unittest.IsolatedAsyncioTestCase):
  async def request(self, body):
    raw = body if isinstance(body, bytes) else json.dumps(body).encode()
    request = Request({'type': 'http', 'method': 'POST', 'path': dashboard.CAMERA.stream_path},
                      AsyncMock(return_value={'type': 'http.request', 'body': raw, 'more_body': False}))
    return await dashboard.camera_stream(request)

  async def test_proxy_forwards_only_camera_list_and_sdp(self):
    cameras = ['road', 'driver', 'wideRoad']
    with patch.object(dashboard, '_request_camera_stream', return_value=(200, {'type': 'answer', 'sdp': 'answer'})) as relay:
      response = await self.request({'cameras': cameras, 'sdp': 'v=0', 'bridge_services_in': ['testJoystick'], 'enabled': False})
    self.assertEqual(response.status_code, 200)
    relay.assert_called_once_with(cameras, 'v=0')
    self.assertEqual(json.loads(response.body), {'type': 'answer', 'sdp': 'answer'})

  async def test_http_route_is_available_at_browser_same_origin(self):
    with patch.object(dashboard, '_request_camera_stream', return_value=(200, {'type': 'answer', 'sdp': 'answer'})) as relay:
      async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=dashboard.app), base_url='http://dashboard:7000') as client:
        response = await client.post('/api/camera/stream', json={'cameras': ['wideRoad'], 'sdp': 'v=0'})
    self.assertEqual(response.status_code, 200)
    self.assertEqual(response.json(), {'type': 'answer', 'sdp': 'answer'})
    relay.assert_called_once_with(['wideRoad'], 'v=0')

  async def test_proxy_rejects_invalid_requests_before_starting_camera(self):
    for body, status in ((b'not json', 400), ([], 400), ({'camera': 'road', 'sdp': 'v=0'}, 400),
                         ({'cameras': ['cluster'], 'sdp': 'v=0'}, 400), ({'cameras': 'road', 'sdp': 'v=0'}, 400),
                         ({'cameras': [], 'sdp': 'v=0'}, 400), ({'cameras': ['road', 'road'], 'sdp': 'v=0'}, 400),
                         ({'cameras': ['road', 'driver', 'wideRoad', 'road'], 'sdp': 'v=0'}, 400),
                         ({'cameras': [None], 'sdp': 'v=0'}, 400), ({'cameras': [['road']], 'sdp': 'v=0'}, 400),
                         ({'cameras': [123], 'sdp': 'v=0'}, 400), ({'cameras': ['road'], 'sdp': 123}, 400),
                         ({'cameras': ['road'], 'sdp': 'bad'}, 400),
                         ({'cameras': ['road'], 'sdp': 'v=0' + 'x' * dashboard.CAMERA.max_sdp_size}, 400),
                         (b'x' * (dashboard.CAMERA.max_sdp_size + 1025), 413)):
      with self.subTest(body=str(body)[:50]), patch.object(dashboard, '_request_camera_stream') as relay:
        self.assertEqual((await self.request(body)).status_code, status)
        relay.assert_not_called()

  async def test_proxy_preserves_service_failure_status(self):
    with patch.object(dashboard, '_request_camera_stream', return_value=(503, {'error': 'service did not start'})):
      response = await self.request({'cameras': ['road'], 'sdp': 'v=0'})
    self.assertEqual(response.status_code, 503)

  async def test_proxy_stops_reading_when_streamed_body_exceeds_limit(self):
    receive = AsyncMock(side_effect=[
      {'type': 'http.request', 'body': b'x' * dashboard.CAMERA.max_sdp_size, 'more_body': True},
      {'type': 'http.request', 'body': b'x' * 1025, 'more_body': True},
    ])
    with patch.object(dashboard, '_request_camera_stream') as relay:
      response = await dashboard.camera_stream(Request({'type': 'http'}, receive))
    self.assertEqual(response.status_code, 413)
    relay.assert_not_called()

  async def test_disconnected_viewer_does_not_replace_current_camera_session(self):
    receive = AsyncMock(side_effect=[
      {'type': 'http.request', 'body': b'{"cameras":["road"],"sdp":"v=0"}', 'more_body': False},
      {'type': 'http.disconnect'},
    ])
    with patch.object(dashboard, '_request_camera_stream') as relay:
      response = await dashboard.camera_stream(Request({'type': 'http'}, receive))
    self.assertEqual(response.status_code, 499)
    relay.assert_not_called()

  async def test_concurrent_start_requests_are_serialized(self):
    first_started, release_first = asyncio.Event(), asyncio.Event()
    calls = []

    async def relay(_function, cameras, _sdp):
      calls.append(cameras)
      if cameras == ['road']:
        first_started.set()
        await release_first.wait()
      return 200, {'type': 'answer', 'sdp': cameras[0]}

    with patch.object(dashboard, 'CAMERA_STREAM_LOCK', asyncio.Lock()), patch.object(dashboard.asyncio, 'to_thread', relay):
      first = asyncio.create_task(self.request({'cameras': ['road'], 'sdp': 'v=0'}))
      await first_started.wait()
      second = asyncio.create_task(self.request({'cameras': ['driver'], 'sdp': 'v=0'}))
      await asyncio.sleep(0)
      self.assertEqual(calls, [['road']])
      release_first.set()
      await asyncio.gather(first, second)
    self.assertEqual(calls, [['road'], ['driver']])


class TestDashboardClusterActions(unittest.IsolatedAsyncioTestCase):
  async def test_touch_endpoints_reject_requests_without_a_client_address(self):
    actions = dashboard.ClusterActions(runner=AsyncMock())
    with patch.object(dashboard, 'CLUSTER_ACTIONS', actions), \
         patch.object(dashboard, 'get_connected_pi_ip', return_value='192.168.0.84'):
      status = await dashboard.cluster_action_status(Request({'type': 'http', 'client': None}))
      self.assertEqual(status.status_code, 403)
      payload = {'action': 'pi_update', 'request_id': 'd' * 32}
      receive = AsyncMock(return_value={'type': 'http.request', 'body': json.dumps(payload).encode(), 'more_body': False})
      submitted = await dashboard.cluster_action_submit(Request({'type': 'http', 'client': None}, receive))
      self.assertEqual(submitted.status_code, 400)
    actions.runner.assert_not_called()

  async def test_touch_job_runs_after_the_http_reply_and_survives_video_disconnect(self):
    started, finish = asyncio.Event(), asyncio.Event()

    async def runner(_command, _timeout):
      started.set()
      await finish.wait()
      return 0, 'CLUSTER_PI_UNCHANGED: already current'

    with tempfile.TemporaryDirectory() as directory:
      root = Path(directory)
      (root / 'pi_update.sh').touch()
      actions = dashboard.ClusterActions(root, runner=runner)
      with patch.object(dashboard, 'CLUSTER_ACTIONS', actions), \
           patch.object(dashboard, 'get_connected_pi_ip', return_value='192.168.0.84') as peer:
        transport = httpx2.ASGITransport(app=dashboard.app, client=('192.168.0.84', 1234))
        async with httpx2.AsyncClient(transport=transport, base_url='http://c4:7000') as client:
          payload = {'action': 'pi_update', 'request_id': 'c' * 32}
          response = await client.post('/api/cluster/actions', json=payload)
          self.assertEqual(response.status_code, 202)
          self.assertEqual(response.json()['state'], 'running')
          await started.wait()
          peer.return_value = None
          repeated = await client.post('/api/cluster/actions', json=payload)
          self.assertEqual(repeated.json()['job_id'], response.json()['job_id'])
          self.assertEqual((await client.get('/api/cluster/actions')).json()['state'], 'running')
          finish.set()
          await asyncio.gather(*actions.tasks)
          result = (await client.get('/api/cluster/actions')).json()
          self.assertEqual(result['state'], 'succeeded')
          self.assertTrue(result['unchanged'])

  async def test_touch_endpoint_rejects_other_clients_and_arbitrary_targets(self):
    actions = dashboard.ClusterActions(runner=AsyncMock())
    with patch.object(dashboard, 'CLUSTER_ACTIONS', actions), \
         patch.object(dashboard, 'get_connected_pi_ip', return_value='192.168.0.84'):
      transport = httpx2.ASGITransport(app=dashboard.app, client=('192.168.0.99', 1234))
      async with httpx2.AsyncClient(transport=transport, base_url='http://c4:7000') as client:
        self.assertEqual((await client.get('/api/cluster/actions')).status_code, 403)
        payload = {'action': 'pi_update', 'request_id': 'd' * 32}
        self.assertEqual((await client.post('/api/cluster/actions', json=payload)).status_code, 403)
        payload['host'] = '192.168.0.84'
        self.assertEqual((await client.post('/api/cluster/actions', json=payload)).status_code, 400)
        self.assertEqual((await client.post('/api/cluster/actions', content=b'x' * 1025)).status_code, 413)
    actions.runner.assert_not_called()


@unittest.skipUnless(shutil.which('node'), 'Node is needed for the mocked browser regression tests')
class TestDashboardCameraJavascript(unittest.TestCase):
  def run_browser(self, scenario):
    # Execute the actual UI code with mocked browser APIs. No sockets or camera.
    harness = r'''
      const assert = require('node:assert/strict');
      const scenario = process.argv[1];
      const timers = new Map(); let nextTimer = 0;
      global.setTimeout = (fn, ms) => {timers.set(++nextTimer, {fn, ms}); return nextTimer;};
      global.clearTimeout = id => timers.delete(id);
      global.requestAnimationFrame = fn => fn();
      global.window = {};
      const cameras = ['road', 'driver', 'wideRoad'];
      const statuses = Object.fromEntries(cameras.map(camera => [camera, {innerText: '', dataset: {}}]));
      const videos = Object.fromEntries(cameras.map(camera => {
        const video = {srcObject: null, play: async () => video.onplaying()};
        return [camera, video];
      }));
      const elements = Object.fromEntries(cameras.flatMap(camera => [
        [`dashboard-camera-${camera}-video`, videos[camera]], [`dashboard-camera-${camera}-status`, statuses[camera]],
      ]));
      global.document = {getElementById: id => elements[id], querySelectorAll: () => Object.values(statuses)};
      let pc, fetches = 0, body, url, fetchSignal;
      const peers = [], received = [];
      const track = camera => ({id: `${camera}:track-${received.length}`, kind: 'video', stopped: 0, stop() {this.stopped++;}});
      global.MediaStream = class {constructor(tracks) {this.tracks = tracks;} getTracks() {return this.tracks;}};
      const sendTracks = peer => {
        const tracks = Object.fromEntries(cameras.map(camera => [camera, track(camera)]));
        received.push(tracks);
        const sharedStream = new MediaStream(Object.values(tracks));
        for (const camera of ['wideRoad', 'road', 'driver']) peer.ontrack({streams: [sharedStream], track: tracks[camera]});
      };
      global.RTCPeerConnection = class {
        constructor() {
          if (scenario === 'constructor_fail') throw new Error('WebRTC initialization failed');
          pc = this; peers.push(this); this.transceivers = []; this.listeners = {};
          this.iceGatheringState = 'new'; this.connectionState = 'new';
        }
        addTransceiver(kind, options) {
          const transceiver = {kind, ...options}; this.transceivers.push(transceiver); return transceiver;
        }
        async createOffer() {return {type:'offer', sdp: scenario === 'no_h264' ? 'v=0\r\na=rtpmap:96 VP8/90000' : 'v=0\r\na=rtpmap:96 H264/90000'};}
        async setLocalDescription(offer) {
          this.localDescription = offer;
          this.iceGatheringState = ['late_ice', 'ice_timeout', 'stop'].includes(scenario) ? 'gathering' : 'complete';
        }
        addEventListener(name, callback) {this.listeners[name] = callback;}
        removeEventListener(name, callback) {if (this.listeners[name] === callback) delete this.listeners[name];}
        async setRemoteDescription(answer) {
          this.answer = answer;
          if (['playing', 'stop_tracks', 'failed', 'replace'].includes(scenario)) sendTracks(this);
        }
        close() {this.closed = true;}
      };
      global.fetch = async (requestUrl, options) => {
        fetches++; url = requestUrl; body = JSON.parse(options.body); fetchSignal = options.signal;
        const waitForAbort = () => new Promise((resolve, reject) => {
          options.signal.addEventListener('abort', () => reject(Object.assign(new Error('Aborted'), {name: 'AbortError'})));
        });
        if (scenario === 'stop_fetch') return await waitForAbort();
        if (scenario === 'answer_timeout') return {ok: true, json: waitForAbort};
        return {ok: scenario !== 'service_fail', status:503, json:async () => scenario === 'service_fail'
          ? {error:'Camera streaming service did not start.'} : {type:'answer', sdp:'answer'}};
      };
    '''
    checks = r'''
      (async () => {
        const started = eval(SCRIPT);
        for (let i=0; i<30; i++) await Promise.resolve();
        if (scenario === 'late_ice') {
          assert.equal(fetches, 0);
          assert.equal([...timers.values()].some(t => t.ms === 2000), false);
          pc.localDescription.sdp += '\r\na=candidate:late-host';
          pc.iceGatheringState = 'complete'; pc.listeners.icegatheringstatechange();
        } else if (scenario === 'ice_timeout') {
          [...timers.values()].find(t => t.ms === 10000).fn();
        } else if (scenario === 'answer_timeout') {
          [...timers.values()].find(t => t.ms === 50000).fn();
        } else if (['stop', 'stop_fetch'].includes(scenario)) {
          eval(STOP);
        }
        await started;
        assert.equal(timers.size, 0);
        if (fetches) {
          assert.equal(url, '/api/camera/stream');
          assert.deepEqual(body.cameras, cameras);
          assert.equal(Object.hasOwn(body, 'camera'), false);
        }
        if (pc) assert.deepEqual(pc.transceivers.map(t => [t.kind, t.direction]), cameras.map(() => ['video', 'recvonly']));
        assert.equal(peers.length, scenario === 'constructor_fail' ? 0 : 1);
        if (scenario === 'late_ice') assert.match(body.sdp, /late-host/);
        if (scenario === 'playing') {
          for (const camera of cameras) {
            assert.equal(statuses[camera].innerText, '● Stream Active');
            assert.equal(statuses[camera].dataset.state, 'active');
            assert.deepEqual(videos[camera].srcObject.getTracks(), [received[0][camera]]);
          }
          videos.road.onwaiting();
          assert.match(statuses.road.innerText, /Waiting/);
          assert.equal(statuses.road.dataset.state, 'idle');
          assert.equal(statuses.driver.innerText, '● Stream Active');
          assert.equal(statuses.wideRoad.innerText, '● Stream Active');
          pc.connectionState = 'disconnected'; pc.onconnectionstatechange();
          for (const status of Object.values(statuses)) assert.equal(status.dataset.state, 'disconnected');
          videos.road.onplaying();
          assert.equal(statuses.road.dataset.state, 'active');
        }
        if (scenario === 'failed' || scenario === 'failed_ko') {
          pc.connectionState = 'failed'; pc.onconnectionstatechange();
          const prompt = scenario === 'failed_ko' ? '카메라 보기 (웹)' : 'Connection failed';
          for (const status of Object.values(statuses)) assert.ok(status.innerText.includes(prompt));
          for (const status of Object.values(statuses)) assert.equal(status.dataset.state, 'error');
          assert.equal(pc.closed, true);
        }
        if (scenario === 'stop') {
          assert.equal(fetches, 0); assert.equal(pc.closed, true);
          assert.equal(Object.keys(pc.listeners).length, 0);
        }
        if (scenario === 'stop_fetch') {
          assert.equal(fetches, 1); assert.equal(pc.closed, true); assert.equal(fetchSignal.aborted, true);
          assert.equal(pc.answer, undefined);
        }
        if (scenario === 'answer_timeout') {
          for (const status of Object.values(statuses)) assert.match(status.innerText, /Camera request timed out/);
          assert.equal(pc.closed, true);
        }
        if (scenario === 'stop_tracks') {
          eval(STOP);
          for (const status of Object.values(statuses)) assert.equal(status.dataset.state, 'idle');
        }
        if (['stop_tracks', 'failed'].includes(scenario)) {
          for (const camera of cameras) {
            assert.equal(received[0][camera].stopped, 1);
            assert.equal(videos[camera].srcObject, null);
          }
          assert.equal(pc.closed, true);
        }
        if (scenario === 'late_track') {
          eval(STOP);
          const late = track('road'); pc.ontrack({streams: [], track: late});
          assert.equal(late.stopped, 1); assert.equal(videos.road.srcObject, null);
        }
        if (scenario === 'replace_track') {
          sendTracks(pc);
          sendTracks(pc);
          eval(STOP);
          for (const group of received) {
            for (const t of Object.values(group)) assert.equal(t.stopped, 1);
          }
        }
        if (scenario === 'replace') {
          const first = pc;
          await eval(SCRIPT);
          assert.equal(first.closed, true); assert.equal(peers.length, 2);
          for (const camera of cameras) {
            assert.equal(received[0][camera].stopped, 1);
            assert.deepEqual(videos[camera].srcObject.getTracks(), [received[1][camera]]);
          }
          const stale = track('driver'); first.ontrack({streams: [], track: stale});
          assert.equal(stale.stopped, 1);
          assert.deepEqual(videos.driver.srcObject.getTracks(), [received[1].driver]);
          eval(STOP);
        }
        if (scenario === 'ice_timeout') {
          assert.equal(fetches, 0);
          for (const status of Object.values(statuses)) assert.match(status.innerText, /discovery timed out/);
        }
        if (scenario === 'no_h264') {
          assert.equal(fetches, 0);
          for (const status of Object.values(statuses)) assert.match(status.innerText, /H.264/);
        }
        if (scenario === 'constructor_fail') for (const status of Object.values(statuses)) assert.match(status.innerText, /initialization failed/);
        if (scenario === 'service_fail') for (const status of Object.values(statuses)) assert.match(status.innerText, /did not start/);
        assert.equal(timers.size, 0);
      })().catch(error => {console.error(error); process.exitCode = 1;});
    '''
    code = harness + '\nconst SCRIPT = ' + json.dumps(dashboard._camera_start_javascript(korean=scenario == 'failed_ko')) + ';\n'
    code += 'const STOP = ' + json.dumps(dashboard.CAMERA.stop_javascript) + ';\n' + checks
    result = subprocess.run([shutil.which('node'), '-e', code, scenario], capture_output=True, text=True, timeout=10)
    self.assertEqual(result.returncode, 0, result.stderr)

  def test_late_ice_candidates_are_included_in_offer(self):
    self.run_browser('late_ice')

  def test_ice_timeout_does_not_post_incomplete_offer(self):
    self.run_browser('ice_timeout')

  def test_out_of_order_tracks_use_separate_camera_streams_and_playback_states(self):
    self.run_browser('playing')

  def test_connection_failure_clears_active_state_and_closes_peer(self):
    self.run_browser('failed')
    self.run_browser('failed_ko')

  def test_stop_during_ice_gathering_cancels_pending_start(self):
    self.run_browser('stop')

  def test_stop_aborts_pending_signaling_and_does_not_apply_answer(self):
    self.run_browser('stop_fetch')

  def test_signaling_timeout_includes_reading_the_answer(self):
    self.run_browser('answer_timeout')

  def test_stop_releases_tracks_for_all_three_cameras(self):
    self.run_browser('stop_tracks')

  def test_late_track_after_stop_is_released(self):
    self.run_browser('late_track')

  def test_replaced_tracks_are_released_once(self):
    self.run_browser('replace_track')

  def test_restart_releases_old_session_and_ignores_its_late_tracks(self):
    self.run_browser('replace')

  def test_missing_codec_and_constructor_errors_are_visible(self):
    self.run_browser('no_h264')
    self.run_browser('constructor_fail')

  def test_proxy_error_is_visible(self):
    self.run_browser('service_fail')


class TestDashboardDrivingLog(unittest.IsolatedAsyncioTestCase):
  async def test_direct_upload_survives_tab_closing_without_sending_segments(self):
    loop = asyncio.get_running_loop()
    with tempfile.TemporaryDirectory() as directory:
      root = Path(directory)
      (root / 'log_upload.sh').touch()

      async def check(read_error):
        client = Client(ui.page(f'/test-direct-upload-{read_error}'))
        callbacks = {}
        on_click = ui.button.on_click
        started, resume = asyncio.Event(), threading.Event()

        def capture(button, callback):
          callbacks[button.text] = callback
          return on_click(button, callback)

        def read(*_args):
          loop.call_soon_threadsafe(started.set)
          assert resume.wait(5)
          if read_error:
            raise OSError("summary unavailable")
          return stub(text='주행', entry_count=1)

        runner = AsyncMock(return_value=(0, 'ok'))
        segment_targets = Mock()
        actions = dashboard.ClusterActions(root, runner=runner, log_file=root / 'cluster_debug.log', segment_targets=segment_targets)
        with patch.object(core, 'loop', loop), patch.object(ui.button, 'on_click', capture), patch.object(ui, 'notify'), \
             patch.object(dashboard, 'CLUSTER_ACTIONS', actions), patch.object(dashboard, 'read_driving_log', side_effect=read):
          with client:
            dashboard.render_tab_logs(ui.tabs())
          upload = asyncio.create_task(callbacks['UPLOAD']())
          try:
            await asyncio.wait_for(started.wait(), 3)
            client.delete()
            upload.cancel()
            with self.assertRaises(asyncio.CancelledError):
              await upload
          finally:
            resume.set()
          await asyncio.gather(*actions.tasks)
          segment_targets.assert_not_called()
          if read_error:
            runner.assert_not_called()
          else:
            runner.assert_awaited_once_with(['bash', str(root / 'log_upload.sh'), '--driving', ANY, str(root / 'cluster_debug.log')], ANY)
          assert actions.active is None

      for failed in (False, True):
        with self.subTest(read_error=failed):
          await check(failed)

  def test_route_upload_detail_only_includes_summary_fields(self):
    result = b'private path\nROUTE_LOG_UPLOAD_RESULT uploaded=52 failed=1 skipped=0 issue=missing_rlog segment=26 curl=0\n'
    assert dashboard.route_upload_detail(result, True) == '전송 52건, 실패 1건, 제외 0건 · 26번 구간 rlog 없음'
    assert dashboard.route_upload_detail(result, False).endswith('segment 26 missing rlog')
    assert dashboard.route_upload_detail(result.replace(b'missing_rlog', b'private'), True) == ''
    failed = result.replace(b'missing_rlog', b'transfer').replace(b'curl=0', b'curl=56')
    assert dashboard.route_upload_detail(failed, True).endswith('26번 구간 전송 실패 (curl 56)')

  async def test_route_upload_waits_for_completion_and_reports_partial_failure(self):
    client = Client(ui.page('/test-dashboard-route-upload'))
    self.addCleanup(client.delete)
    tabs = stub(value='LOGS', on_value_change=Mock())
    route = dashboard.Route('drive', [Path('drive--0')])
    callbacks = {}
    on_click = ui.button.on_click

    def capture(button, callback):
      callbacks[button.text] = callback
      return on_click(button, callback)

    with client, patch.object(core, 'loop', asyncio.get_running_loop()), patch.object(dashboard, 'get_routes', return_value=[route]), \
         patch.object(ui.button, 'on_click', capture), patch.object(ui, 'notify') as notify, \
         patch.object(asyncio, 'create_subprocess_exec', new_callable=AsyncMock) as launch:
      dashboard.render_tab_logs(tabs)
      await tabs.on_value_change.call_args.args[0](tabs)
      for code, expected in ((2, 'warning'), (1, 'negative'), (0, 'positive')):
        notify.reset_mock()
        wait = AsyncMock(return_value=code)
        launch.return_value = stub(wait=wait)
        await callbacks['ROUTE UPLOAD']()
        wait.assert_awaited_once()
        assert launch.call_args.args[-1] == 'drive--0'
        assert '--wait-closed' in launch.call_args.args
        assert [call.kwargs['type'] for call in notify.call_args_list] == ['info', expected]

  async def test_route_list_is_loaded_on_tab_entry_and_preserves_an_existing_selection(self):
    client = Client(ui.page('/test-dashboard-log-routes'))
    self.addCleanup(client.delete)
    tabs = mutable_stub(value='FUNCTIONS', on_value_change=Mock())
    a, b, c = (dashboard.Route(name) for name in ('a', 'b', 'c'))
    with client, patch.object(core, 'loop', asyncio.get_running_loop()), \
         patch.object(dashboard, 'get_routes', side_effect=[[a, b], [c, b], [c]]) as scan:
      dashboard.render_tab_logs(tabs)
      refresh = tabs.on_value_change.call_args.args[0]
      await refresh(tabs)
      scan.assert_not_called()
      tabs.value = 'LOGS'
      await refresh(tabs)
      select = next(element for element in client.elements.values() if isinstance(element, ui.select) and 'a' in element.options)
      self.assertEqual(select.value, 'a')
      select.set_value('b')
      await refresh(tabs)
      self.assertEqual(select.value, 'b')
      await refresh(tabs)
      self.assertEqual(select.value, 'c')

  def test_log_preview_reads_a_bounded_tail_and_preserves_utf8(self):
    with tempfile.TemporaryDirectory() as directory, patch.object(dashboard, 'LOGS', replace(dashboard.LOGS, preview_bytes=6)):
      path = Path(directory) / 'test.log'
      path.write_bytes('한글'.encode())
      self.assertEqual(dashboard._read_log_preview(path), ('한글', False))
      path.write_bytes('한글!!'.encode())
      self.assertEqual(dashboard._read_log_preview(path), ('글!!', True))

  async def test_driving_debug_upload_uses_the_displayed_snapshot(self):
    client = Client(ui.page('/test-dashboard-driving-debug'))
    self.addCleanup(client.delete)
    callbacks = {}
    uploaded = []
    on_click = ui.button.on_click

    def capture(button, callback):
      callbacks[button.text] = callback
      return on_click(button, callback)

    def record_upload(_name, _script, args):
      path = Path(args[0])
      uploaded.append((path, path.read_bytes().decode('utf-8')))
      return 0

    def runner(command, _budget):
      assert command[2] == '--driving'
      path = Path(command[3])
      uploaded.append((path, path.read_bytes().decode('utf-8')))
      return 0, 'ok'

    with tempfile.TemporaryDirectory() as directory:
      root = Path(directory)
      can_missing = root / 'can_missing.log'
      (root / 'log_upload.sh').touch()
      run_upload = AsyncMock(side_effect=runner)
      segment_targets = Mock()
      actions = dashboard.ClusterActions(root, runner=run_upload, log_file=root / 'cluster_debug.log', segment_targets=segment_targets)
      can_missing.touch()
      navi = root / 'navi_debug.log'
      navi.write_text('2026-11-26 10:05:00.100 [INFO] road <limit> changed\n', encoding='utf-8')
      (root / 'cruise_debug.log').write_text('2026-11-26 10:05:00.200 [DEBUG] SET changed\n', encoding='utf-8')
      (root / 'traffic_debug.log').write_text('2026-11-26 10:05:00.300 [DEBUG] stop detected\n', encoding='utf-8')
      (root / 'swaglog.0000000001').write_text(json.dumps({
        'created': dashboard.datetime(2026, 11, 26, 10, 5, 0, 400000).timestamp(),
        'msg': {'event$s': 'selfdrived.lagging', 'loop_avg_ms$f': 12.4},
      }) + '\n', encoding='utf-8')

      with client, patch.object(core, 'loop', asyncio.get_running_loop()), \
           patch.object(dashboard, 'LOGS', replace(dashboard.LOGS, directory=root)), \
           patch.object(dashboard, 'get_routes', return_value=[]), patch.object(ui, 'run_javascript'), \
           patch.object(ui.button, 'on_click', capture), patch.object(ui, 'notify') as notify, \
           patch.object(dashboard, 'CLUSTER_ACTIONS', actions), patch.object(dashboard, 'get_param_text') as get_param, \
           patch.object(dashboard, 'run_script_async', AsyncMock(side_effect=record_upload)) as run_script:
        language = dashboard.DashboardLanguage(korean=False)
        dashboard.render_tab_logs(ui.tabs(), language)
        selection = next(element for element in client.elements.values() if isinstance(element, ui.select) and 'CAN Missing' in element.options)
        self.assertTrue({'Navi Debug', 'Cruise Debug', 'Traffic Debug'}.isdisjoint(selection.options))
        self.assertEqual(selection.value, dashboard.LOGS.driving_debug)
        self.assertIn('UPLOAD', callbacks)
        self.assertNotIn('DOWNLOAD', callbacks)
        await callbacks['VIEW']()

        viewer = next(element for element in client.elements.values() if isinstance(element, ui.html) and '[NAVI]' in element.content)
        displayed = viewer.content
        language.korean = True
        self.assertEqual(viewer.content, displayed)
        self.assertIn('road &lt;limit&gt; changed', displayed)
        tags = [displayed.index(tag) for tag in ('[NAVI]', '[CRUISE]', '[TRAFFIC]', '[SELFDRIVED]')]
        self.assertEqual(tags, sorted(tags))
        with navi.open('a', encoding='utf-8') as log_file:
          log_file.write('2026-11-26 10:05:01.000 [INFO] subsequent update\n')

        await callbacks['UPLOAD']()
        (snapshot, text), = uploaded
        run_upload.assert_awaited_once_with(['bash', str(root / 'log_upload.sh'), '--driving', str(snapshot), str(root / 'cluster_debug.log')], ANY)
        assert [call.kwargs['type'] for call in notify.call_args_list] == ['info', 'positive']
        assert all('구간' not in call.args[0] for call in notify.call_args_list)
        self.assertEqual(displayed, dashboard.html_lib.escape(text))
        self.assertEqual(snapshot.name, 'driving_debug.log')
        self.assertFalse(snapshot.parent.exists())

        selection.set_value('CAN Missing')
        await callbacks['VIEW']()
        self.assertEqual(viewer.content, '')
        hint = next(e for e in client.elements.values() if isinstance(e, ui.label) and '보기 버튼' in e.text)
        self.assertFalse(hint.visible)
        await callbacks['UPLOAD']()
        run_script.assert_awaited_with('Log Upload', f'{dashboard.PATHS.scripts}/log_upload.sh', args=[str(can_missing)])
        run_upload.assert_awaited_once()
        self.assertEqual(uploaded[-1][0], can_missing)

        selection.set_value(dashboard.LOGS.driving_debug)
        await callbacks['UPLOAD']()
        self.assertIn('subsequent update', uploaded[-1][1])
        self.assertIn('subsequent update', viewer.content)
        assert run_upload.await_count == 2
        for result, level in (((0, 'CLUSTER_LOG_WARNING: retry'), 'warning'), ((1, 'failed'), 'negative')):
          notify.reset_mock()
          run_upload.side_effect = [result]
          await callbacks['UPLOAD']()
          assert [call.kwargs['type'] for call in notify.call_args_list] == ['info', level]
          assert all('구간' not in call.args[0] for call in notify.call_args_list)
        segment_targets.assert_not_called()
        get_param.assert_not_called()


class TestDashboardCommitUpdates(unittest.IsolatedAsyncioTestCase):
  async def asyncSetUp(self):
    loop = patch.object(core, 'loop', asyncio.get_running_loop())
    loop.start()
    self.addCleanup(loop.stop)

  @contextmanager
  def functions_page(self, values):
    client = Client(ui.page(f'/test-dashboard-commits-{id(values)}'))
    self.addCleanup(client.delete)
    state = stub(client=client, callbacks={}, params=Mock(get=Mock(side_effect=values.get)), notify=Mock())
    on_click = ui.button.on_click

    def capture(button, callback):
      state.callbacks[button.text] = callback
      return on_click(button, callback)

    with client, patch.object(dashboard, 'params', state.params), patch.object(dashboard, 'get_list_from_file', return_value=[]), \
         patch.object(ui.button, 'on_click', capture), patch.object(ui, 'notify', state.notify):
      dashboard.render_tab_functions()
      yield state

  @staticmethod
  def button_texts(client):
    return [element.text for element in client.elements.values() if isinstance(element, ui.button)]

  @staticmethod
  def status_card(client):
    return next(element.content for element in client.elements.values() if isinstance(element, ui.html) and 'UPDATE STATUS' in element.content)

  async def test_restart_precedes_reboot_and_runs_a_separate_command(self):
    with self.functions_page({}) as state, patch.object(dashboard, 'run_script_async', AsyncMock()) as restart, \
         patch.object(dashboard.subprocess, 'Popen') as reboot:
      buttons = [e for e in state.client.elements.values() if isinstance(e, ui.button) and e.text in ('RESTART', 'REBOOT')]
      self.assertEqual([button.text for button in buttons], ['RESTART', 'REBOOT'])
      self.assertIs(buttons[0].parent_slot, buttons[1].parent_slot)
      self.assertIn('power-actions', buttons[0].parent_slot.parent.classes)
      self.assertIn('btn-restart', buttons[0].classes)
      self.assertIn('btn-reboot', buttons[1].classes)
      await state.callbacks['RESTART']()
      restart.assert_awaited_once_with('Restart', f'{dashboard.PATHS.scripts}/restart.sh')
      reboot.assert_not_called()
      state.callbacks['REBOOT']()
      reboot.assert_called_once_with(['sudo', 'reboot'], start_new_session=True)
      restart.assert_awaited_once()

  def test_parser_validates_full_hashes_and_preserves_short_hash_compatibility(self):
    for local, remote in [('a' * 40, 'b' * 40), ('a' * 40, 'a' * 40), ('1234567', 'abcdef0')]:
      operator = '==' if local == remote else '!='
      with self.subTest(local=local, remote=remote):
        self.assertEqual(dashboard._parse_commit_compare(f'"{local}" {operator} "{remote}"\n'), (local, operator, remote))
    for output in ['', 'garbage', '"ERROR" != "ERROR"', '"aaaaaaa" != "aaaaaaa"', '"aaaaaaa" == "bbbbbbb"',
                   '"aaaaaaa" != "bbbbbbb" != "ccccccc"', '"" == ""', '<script> != "bbbbbbb"']:
      with self.subTest(output=output):
        self.assertIsNone(dashboard._parse_commit_compare(output))

  def test_full_hashes_are_shortened_for_display_without_changing_update_detection(self):
    local = 'a' * 40
    for remote in [local, 'b' * 40, local[:7] + 'b' * 33]:
      operator = '==' if local == remote else '!='
      for as_bytes in [False, True]:
        comparison = f'"{local}" {operator} "{remote}"'
        with self.subTest(remote=remote, as_bytes=as_bytes), \
             self.functions_page({'CommitCompare': comparison.encode() if as_bytes else comparison}) as state:
          status = self.status_card(state.client)
          self.assertIn(f'{local[:7]}', status)
          self.assertIn(remote[:7], status)
          self.assertNotIn(local, status)
          self.assertIn('card-success' if local == remote else 'card-danger', status)
          self.assertEqual('GIT PULL NOW' in self.button_texts(state.client), local != remote)

  def test_missing_or_invalid_result_never_offers_git_pull(self):
    for output in [None, '', '"ERROR" != "ERROR"', '"aaaaaaa" != "aaaaaaa"', '"aaaaaaa" == "bbbbbbb"',
                   'garbage != garbage', '"aaaaaaa" != "bbbbbbb" != "ccccccc"']:
      with self.subTest(output=output), self.functions_page({'CommitCompare': output}) as state:
        self.assertNotIn('GIT PULL NOW', self.button_texts(state.client))
        self.assertNotIn('card-success', self.status_card(state.client))

  async def test_successful_check_refreshes_status_and_enables_pull(self):
    values = {}

    async def check(*_args, **_kwargs):
      values['CommitCompare'] = f'"{"a" * 40}" != "{"b" * 40}"'
      return 0

    with self.functions_page(values) as state, patch.object(dashboard, 'run_script_async', AsyncMock(side_effect=check)) as run:
      await state.callbacks['CHECK UPDATES']()
      await asyncio.sleep(0)
      run.assert_awaited_once_with('Commit Check', f'{dashboard.PATHS.scripts}/commit_compare.sh', on_error=ANY)
      self.assertTrue(callable(run.await_args.kwargs['on_error']))
      self.assertIn('GIT PULL NOW', self.button_texts(state.client))
      self.assertIn('card-danger', self.status_card(state.client))
      self.assertIn('aaaaaaa', self.status_card(state.client))

  async def test_failed_check_hides_previous_update_even_if_process_cannot_clear_params(self):
    for clear_result in [False, True]:
      values = {'CommitCompare': '"aaaaaaa" != "bbbbbbb"'}

      async def fail(*_args, clear=clear_result, stored=values, on_error, **_kwargs):
        if clear:
          stored.pop('CommitCompare')
        on_error('fatal: <branch> & proxy unavailable')
        return 1

      with self.subTest(clear_result=clear_result), self.functions_page(values) as state, \
           patch.object(dashboard, 'run_script_async', AsyncMock(side_effect=fail)) as run:
        self.assertIn('GIT PULL NOW', self.button_texts(state.client))
        previous_pull = state.callbacks['GIT PULL NOW']
        await state.callbacks['CHECK UPDATES']()
        await asyncio.sleep(0)
        self.assertNotIn('GIT PULL NOW', self.button_texts(state.client))
        status = self.status_card(state.client)
        self.assertIn('card-danger', status)
        self.assertIn('failed', status.lower())
        self.assertIn('fatal: &lt;branch&gt; &amp; proxy unavailable', status)
        self.assertNotIn('<branch>', status)
        await previous_pull()
        await asyncio.sleep(0)
        self.assertEqual(run.await_count, 1)
        self.assertIn('fatal: &lt;branch&gt; &amp; proxy unavailable', self.status_card(state.client))

  async def test_failed_check_without_error_output_displays_exit_code(self):
    with self.functions_page({'CommitCompare': '"aaaaaaa" != "bbbbbbb"'}) as state, \
         patch.object(dashboard, 'run_script_async', AsyncMock(return_value=7)):
      await state.callbacks['CHECK UPDATES']()
      await asyncio.sleep(0)
      self.assertIn('exited with code 7', self.status_card(state.client))
      self.assertNotIn('GIT PULL NOW', self.button_texts(state.client))

  async def test_success_exit_without_valid_result_is_not_reported_as_current(self):
    for output in [None, '"ERROR" != "ERROR"', '"aaaaaaa" == "bbbbbbb"']:
      with self.subTest(output=output), self.functions_page({'CommitCompare': output}) as state, \
           patch.object(dashboard, 'run_script_async', AsyncMock(return_value=0)):
        await state.callbacks['CHECK UPDATES']()
        await asyncio.sleep(0)
        self.assertNotIn('GIT PULL NOW', self.button_texts(state.client))
        status = self.status_card(state.client)
        self.assertIn('card-danger', status)
        self.assertIn('failed', status.lower())
        self.assertIn('비교 결과를 읽을 수 없습니다.', status)

  async def test_running_check_hides_pull_and_ignores_duplicate_check(self):
    entered, finish = asyncio.Event(), asyncio.Event()

    async def wait_for_result(*_args, **_kwargs):
      entered.set()
      await finish.wait()
      return 0

    with self.functions_page({'CommitCompare': '"aaaaaaa" != "bbbbbbb"'}) as state, \
         patch.object(dashboard, 'run_script_async', AsyncMock(side_effect=wait_for_result)) as run:
      old_pull = state.callbacks['GIT PULL NOW']
      first = asyncio.create_task(state.callbacks['CHECK UPDATES']())
      try:
        await asyncio.wait_for(entered.wait(), 1)
        await asyncio.sleep(0)
        self.assertNotIn('GIT PULL NOW', self.button_texts(state.client))
        self.assertIn('checking', self.status_card(state.client).lower())
        check = next(element for element in state.client.elements.values() if isinstance(element, ui.button) and element.text == 'CHECK UPDATES')
        self.assertFalse(check.enabled)
        await state.callbacks['CHECK UPDATES']()
        await old_pull()
        self.assertEqual(run.await_count, 1)
      finally:
        finish.set()
        await first

  async def test_old_pull_callback_rechecks_latest_result_before_launching(self):
    for new_result in [None, '"aaaaaaa" == "aaaaaaa"', '"ERROR" != "ERROR"']:
      values = {'CommitCompare': '"aaaaaaa" != "bbbbbbb"'}
      with self.subTest(new_result=new_result), self.functions_page(values) as state, \
           patch.object(dashboard, 'run_script_async', AsyncMock()) as run:
        pull = state.callbacks['GIT PULL NOW']
        values['CommitCompare'] = new_result
        await pull()
        await asyncio.sleep(0)
        run.assert_not_awaited()
        self.assertNotIn('GIT PULL NOW', self.button_texts(state.client))
        state.notify.assert_called()

  async def test_valid_pull_uses_existing_modal_runner(self):
    with self.functions_page({'CommitCompare': '"aaaaaaa" != "bbbbbbb"'}) as state, \
         patch.object(dashboard, 'run_script_async', AsyncMock(return_value=0)) as run:
      await state.callbacks['GIT PULL NOW']()
      await asyncio.sleep(0)
      run.assert_awaited_once_with('Git Pull', f'{dashboard.PATHS.scripts}/gitpull.sh', show_modal=True)

  async def test_successful_retry_clears_failure_and_restores_update_button(self):
    values = {'CommitCompare': '"aaaaaaa" != "bbbbbbb"'}
    results = iter((1, 0))

    async def check(*_args, on_error, **_kwargs):
      result = next(results)
      if result:
        on_error('fatal: proxy unavailable')
      return result

    with self.functions_page(values) as state, patch.object(dashboard, 'run_script_async', AsyncMock(side_effect=check)) as run:
      await state.callbacks['CHECK UPDATES']()
      await asyncio.sleep(0)
      self.assertIn('failed', self.status_card(state.client).lower())
      self.assertIn('fatal: proxy unavailable', self.status_card(state.client))
      self.assertNotIn('GIT PULL NOW', self.button_texts(state.client))
      check = next(element for element in state.client.elements.values() if isinstance(element, ui.button) and element.text == 'CHECK UPDATES')
      self.assertTrue(check.enabled)
      await state.callbacks['CHECK UPDATES']()
      await asyncio.sleep(0)
      self.assertEqual(run.await_count, 2)
      self.assertIn('GIT PULL NOW', self.button_texts(state.client))
      self.assertNotIn('failed', self.status_card(state.client).lower())
      self.assertNotIn('proxy unavailable', self.status_card(state.client))

  async def test_check_notifications_survive_refresh_of_clicked_button_slot(self):
    notify = ui.notify
    values = {'CommitCompare': '"aaaaaaa" != "bbbbbbb"'}
    results = iter(((1, 'fatal: remote unavailable'), (0, '')))

    async def command(*_args):
      await asyncio.sleep(0)
      gc.collect()
      return next(results)

    with self.functions_page(values) as state, patch.object(ui, 'notify', wraps=notify) as notifications, \
         patch.object(dashboard, '_run_command', AsyncMock(side_effect=command)) as run:
      for failed in (True, False):
        check = next(element for element in state.client.elements.values() if isinstance(element, ui.button) and element.text == 'CHECK UPDATES')
        with check.parent_slot:
          await state.callbacks['CHECK UPDATES']()
        await asyncio.sleep(0)
        self.assertTrue(check.is_deleted)
        self.assertEqual('GIT PULL NOW' in self.button_texts(state.client), not failed)
        self.assertEqual('fatal: remote unavailable' in self.status_card(state.client), failed)
      self.assertEqual(run.await_count, 2)
      notifications.assert_any_call('[Commit Check] 에러: fatal: remote unavailable', type='negative', position='top')
      notifications.assert_any_call('[Commit Check] 완료', type='positive', position='top')


class TestDashboardAsync(unittest.IsolatedAsyncioTestCase):
  async def test_runner_reports_stderr_failure_to_error_callback(self):
    with tempfile.TemporaryDirectory() as tmp:
      script = Path(tmp) / 'failed_check.py'
      script.write_text("import sys\nprint('fatal: remote unavailable', file=sys.stderr)\nsys.exit(1)\n", encoding='utf-8')
      for show_modal in (False, True):
        with self.subTest(show_modal=show_modal):
          client = Client(ui.page(f'/test-dashboard-error-output-{show_modal}'))
          self.addCleanup(client.delete)
          error = Mock()
          with client, patch.object(ui, 'notify'), patch.object(ui, 'run_javascript'):
            result = await dashboard.run_script_async('Commit Check', str(script), show_modal=show_modal, on_error=error)
          self.assertEqual(result, 1)
          error.assert_called_once_with('fatal: remote unavailable')

  async def test_runner_reports_process_launch_exception_to_error_callback(self):
    for show_modal in (False, True):
      with self.subTest(show_modal=show_modal):
        client = Client(ui.page(f'/test-dashboard-error-launch-{show_modal}'))
        self.addCleanup(client.delete)
        error = Mock()
        with client, patch.object(ui, 'notify'), patch.object(ui, 'run_javascript'), \
             patch.object(dashboard.asyncio, 'create_subprocess_exec', AsyncMock(side_effect=FileNotFoundError('bash not found'))):
          result = await dashboard.run_script_async('Commit Check', '/tmp/commit_compare.sh', show_modal=show_modal, on_error=error)
        self.assertEqual(result, 1)
        error.assert_called_once_with('bash not found')

  async def test_successful_runner_does_not_report_error(self):
    for show_modal in (False, True):
      with self.subTest(show_modal=show_modal):
        client = Client(ui.page(f'/test-dashboard-no-error-{show_modal}'))
        self.addCleanup(client.delete)
        error = Mock()
        with client, patch.object(ui, 'notify'), patch.object(ui, 'run_javascript'), \
             patch.object(dashboard, '_run_command', AsyncMock(return_value=(0, 'complete'))):
          self.assertEqual(await dashboard.run_script_async('Commit Check', '/tmp/check.sh', show_modal=show_modal, on_error=error), 0)
        error.assert_not_called()

  async def test_command_captures_stdout_and_stderr(self):
    snapshots = []
    code, output = await dashboard._run_command(
      [sys.executable, '-c', "import sys; print('stdout', flush=True); print('stderr', file=sys.stderr); sys.exit(7)"],
      snapshots.append,
    )
    self.assertEqual(code, 7)
    self.assertIn('stdout', output)
    self.assertIn('stderr', output)
    self.assertTrue(snapshots)

  async def test_large_output_without_newlines_is_bounded(self):
    with patch.object(dashboard, 'COMMAND', replace(dashboard.COMMAND, max_output_chars=1024)):
      code, output = await dashboard._run_command([sys.executable, '-c', "print('x' * 200000, end='TAIL')"])
    self.assertEqual(code, 0)
    self.assertEqual(len(output), 1024)
    self.assertTrue(output.endswith('TAIL'))

  async def test_split_utf8_output_is_decoded_correctly(self):
    process = Mock(returncode=0)
    process.stdout.read = AsyncMock(side_effect=[b'\xed', b'\x95\x9c', b''])
    process.wait = AsyncMock(return_value=0)
    with patch.object(dashboard.asyncio, 'create_subprocess_exec', AsyncMock(return_value=process)):
      code, output = await dashboard._run_command(['mock'])
    self.assertEqual((code, output), (0, '한'))

  async def test_missing_command_output_pipe_reports_error_and_reaps_process(self):
    process = stub(stdout=None, returncode=None, terminate=Mock(), wait=AsyncMock(return_value=0))
    with patch.object(dashboard.asyncio, 'create_subprocess_exec', AsyncMock(return_value=process)), \
         self.assertRaisesRegex(RuntimeError, 'Command output pipe was not created'):
      await dashboard._run_command(['mock'])
    process.terminate.assert_called_once_with()
    process.wait.assert_awaited_once_with()

  async def test_cancellation_reaps_process(self):
    created = asyncio.Event()
    processes = []
    create = asyncio.create_subprocess_exec

    async def record_process(*args, **kwargs):
      process = await create(*args, **kwargs)
      processes.append(process)
      created.set()
      return process

    with patch.object(dashboard.asyncio, 'create_subprocess_exec', record_process):
      task = asyncio.create_task(dashboard._run_command([sys.executable, '-c', 'import time; time.sleep(60)']))
      await asyncio.wait_for(created.wait(), 5)
      task.cancel()
      with self.assertRaises(asyncio.CancelledError):
        await task
    self.assertIsNotNone(processes[0].returncode)

  async def test_tmux_capture_failure_does_not_overwrite_previous_log(self):
    with tempfile.TemporaryDirectory() as tmp:
      path = Path(tmp) / 'tmux_console.log'
      path.write_text('previous capture', encoding='utf-8')
      with patch.object(dashboard, 'LOGS', replace(dashboard.LOGS, directory=path.parent)), \
           patch.object(dashboard, '_run_command', AsyncMock(side_effect=[(0, ''), (1, 'no server running')])):
        with self.assertRaisesRegex(RuntimeError, 'no server running'):
          await dashboard.save_tmux_log()
      self.assertEqual(path.read_text(encoding='utf-8'), 'previous capture')

  async def test_tmux_capture_saves_only_successful_output(self):
    with tempfile.TemporaryDirectory() as tmp:
      path = Path(tmp) / 'tmux_console.log'
      with patch.object(dashboard, 'LOGS', replace(dashboard.LOGS, directory=path.parent)), \
           patch.object(dashboard, '_run_command', AsyncMock(side_effect=[(0, ''), (0, 'captured')])) as command:
        self.assertEqual(await dashboard.save_tmux_log(), path)
      self.assertEqual(path.read_text(encoding='utf-8'), 'captured')
      self.assertEqual(command.call_args.args[0][-1], '-500')

  async def test_notifications_include_stdout_errors(self):
    with patch.object(dashboard, '_run_command', AsyncMock(return_value=(1, 'ERROR: file not found'))), \
         patch.object(ui, 'notify') as notify:
      self.assertEqual(await dashboard.run_script_async('Upload', '/tmp/test.sh'), 1)
      self.assertIn('ERROR: file not found', notify.call_args.args[0])

  async def test_partial_cluster_upload_reports_warning_without_failing_c4_upload(self):
    pi_warning = 'C4 로그 업로드 완료. Pi 로그 수집에 실패했습니다.'
    crash_warning = 'Crash 로그는 다음 업로드에서 재시도합니다.'
    for output, expected in (
      (f'CLUSTER_PI_LOG_WARNING: {pi_warning}\n', [pi_warning]),
      (f'CLUSTER_LOG_WARNING: {crash_warning}\n', [crash_warning]),
      (f'CLUSTER_LOG_WARNING: {crash_warning}\nCLUSTER_PI_LOG_WARNING: {pi_warning}\n', [crash_warning, pi_warning]),
    ):
      with self.subTest(output=output), \
           patch.object(dashboard, '_run_command', AsyncMock(return_value=(0, output))), patch.object(ui, 'notify') as notify:
        self.assertEqual(await dashboard.run_script_async('Log Upload', '/data/openpilot/scripts/log_upload.sh'), 0)
        for warning in expected:
          self.assertIn(warning, notify.call_args.args[0])
        self.assertEqual(notify.call_args.kwargs['type'], 'warning')

  async def test_complete_cluster_upload_reports_success(self):
    with patch.object(dashboard, '_run_command', AsyncMock(return_value=(0, 'C4 and Pi logs uploaded'))), \
         patch.object(ui, 'notify') as notify:
      self.assertEqual(await dashboard.run_script_async('Log Upload', '/data/openpilot/scripts/log_upload.sh'), 0)
      self.assertEqual(notify.call_args.kwargs['type'], 'positive')

  async def test_pi_warning_marker_does_not_change_other_scripts(self):
    with patch.object(dashboard, '_run_command', AsyncMock(return_value=(0, 'CLUSTER_PI_LOG_WARNING: unrelated output'))), \
         patch.object(ui, 'notify') as notify:
      self.assertEqual(await dashboard.run_script_async('Other', '/tmp/other.sh'), 0)
      self.assertEqual(notify.call_args.kwargs['type'], 'positive')

  async def test_closing_command_dialog_releases_its_ui_while_command_finishes(self):
    client = Client(ui.page('/test-dashboard-close-modal'))
    self.addCleanup(client.delete)

    async def command(_args, on_output):
      dialog = next(element for element in client.elements.values() if isinstance(element, ui.dialog))
      dialog.close()
      self.assertTrue(dialog.is_deleted)
      on_output('late output')
      return 0, 'done'

    with client, patch.object(ui, 'run_javascript') as js, patch.object(dashboard, '_run_command', side_effect=command):
      self.assertEqual(await dashboard.run_script_async('Update', '/tmp/check.sh', show_modal=True), 0)
      js.assert_called_once()

  async def test_git_pull_modal_does_not_reboot(self):
    client = Client(ui.page('/test-dashboard-modal'))
    self.addCleanup(client.delete)
    with client, patch.object(ui, 'run_javascript'), \
         patch.object(dashboard, '_run_command', AsyncMock(return_value=(0, 'tmux started'))), \
         patch.object(dashboard.subprocess, 'Popen') as popen:
      code = await dashboard.run_script_async('Git Pull', '/tmp/gitpull.sh', show_modal=True)
    self.assertEqual(code, 0)
    popen.assert_not_called()
    self.assertTrue(any('tmux에서 업데이트를 시작했습니다.' in element.content for element in client.elements.values() if isinstance(element, ui.html)))

  async def test_page_builds_with_stale_selections_and_byte_params(self):
    client = Client(ui.page('/test-dashboard-page'))
    self.addCleanup(client.delete)
    values = {'SelectedManufacturer': b'HYUNDAI', 'SelectedCar': 'removed car', 'SelectedBranch': 'removed branch'}
    params = Mock(get=Mock(side_effect=values.get), get_bool=Mock(return_value=False))
    with client, patch.object(dashboard, 'params', params), patch.object(ui, 'run_javascript'), patch.object(ui, 'timer'), \
         patch.object(dashboard, 'get_list_from_file', return_value=[]), patch.object(dashboard, 'get_routes', return_value=[]):
      dashboard.main_page()
    for selector in ('.dashboard-header', '.pill-card', '.device-position-grid', '.toggle-list', '.camera-status',
                     '#dashboard-drives', '.log-viewer', '.btn-restart', '.btn-reboot', '.btn-drives-refresh', '.toggle-groups'):
      self.assertIn(selector, client.head_html)
    selects = [element for element in client.elements.values() if isinstance(element, ui.select)]
    self.assertEqual([element.value for element in selects[:3]], ['HYUNDAI', '[ Not Selected ]', '[ Not Selected ]'])
    self.assertIn('DEVICE', [element._props['name'] for element in client.elements.values() if isinstance(element, ui.tab)])


if __name__ == '__main__':
  unittest.main()
