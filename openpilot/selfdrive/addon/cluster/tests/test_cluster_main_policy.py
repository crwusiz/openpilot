import importlib.util
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from openpilot.selfdrive.addon.cluster import cluster_run
from openpilot.selfdrive.addon.cluster.cluster_config import DISPLAY, NETWORK, USB, selected_transport
from openpilot.selfdrive.addon.cluster.cluster_frame_clock import ClusterFrameClock


@pytest.fixture
def cluster(monkeypatch):
  config = SimpleNamespace(params=Mock(), display_transport="usb", fps=20, width=10, height=10)
  config.params.get.return_value = "usb"
  display = Mock(connected=True)
  pipeline = Mock()
  pipeline.close.return_value = True
  pipeline.get_stats.return_value = {"sent": 0}
  camera, models, renderer = Mock(), Mock(), Mock()
  camera_factory = Mock(return_value=camera)
  display_factory = Mock(return_value=display)
  policy = Mock(return_value=True)
  logs = Mock()
  prefix = "openpilot.selfdrive.addon.cluster."
  modules = {
    "setproctitle": SimpleNamespace(setproctitle=Mock()),
    "openpilot.common.realtime": SimpleNamespace(set_core_affinity=Mock()),
    "openpilot.common.swaglog": SimpleNamespace(cloudlog=Mock()),
    prefix + "cluster_config": SimpleNamespace(ClusterConfig=lambda: config, DISPLAY=DISPLAY, NETWORK=NETWORK,
                                               USB=USB, selected_transport=selected_transport),
    prefix + "cluster_logging": logs,
    prefix + "cluster_display_pipeline": SimpleNamespace(ClusterDisplayPipeline=lambda d: pipeline),
    prefix + "cluster_live_camera": SimpleNamespace(ClusterLiveCamera=camera_factory),
    prefix + "cluster_models": SimpleNamespace(ClusterModels=lambda: models),
    prefix + "cluster_renderer": SimpleNamespace(ClusterRenderer=lambda c: renderer),
    prefix + "cluster_policy": SimpleNamespace(enforce_cluster_transport=policy),
    prefix + "dependencies": SimpleNamespace(ensure_cluster_dependencies=Mock(return_value=True)),
    prefix + "cluster_frame_clock": SimpleNamespace(ClusterFrameClock=lambda fps: module.ClusterFrameClock(fps)),
  }
  for name, module in modules.items():
    monkeypatch.setitem(sys.modules, name, module)
  spec = importlib.util.spec_from_file_location("cluster_runtime_under_test", Path(__file__).parents[1] / "usb_display/runtime.py")
  module = importlib.util.module_from_spec(spec)
  spec.loader.exec_module(module)
  module.ClusterFrameClock = ClusterFrameClock
  monkeypatch.setattr(module, "publish_cluster_connection", Mock())
  monkeypatch.setitem(sys.modules, prefix + "usb_display.runtime", module)
  for backend in ("usb_display", "hdmi_display"):
    spec = importlib.util.spec_from_file_location(prefix + backend + ".main", Path(__file__).parents[1] / backend / "main.py")
    backend_module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(backend_module)
    monkeypatch.setitem(sys.modules, prefix + backend + ".main", backend_module)
  def run_usb(config):
    display = display_factory(config)
    clock = module.ClusterFrameClock(config.fps)
    def wait_for_frame(_camera, previous):
      clock.wait()
      return previous
    return module.run_composed_cluster(config, display, wait_for_frame=wait_for_frame, check_runtime=display.check_encoder)
  monkeypatch.setattr(sys.modules[prefix + "usb_display.main"], "run_usb_cluster", run_usb)
  monkeypatch.setattr(cluster_run, "configure_cluster_runtime", Mock())
  monkeypatch.setattr(module.signal, "signal", Mock())
  return SimpleNamespace(module=module, config=config, display=display, pipeline=pipeline, policy=policy,
                         camera=camera, camera_factory=camera_factory, display_factory=display_factory, models=models,
                         run=cluster_run.main, logs=logs, dependencies=modules[prefix + "dependencies"].ensure_cluster_dependencies)


def test_existing_egpu_prevents_opening_usb_display(cluster):
  cluster.policy.return_value = False
  cluster.run()
  cluster.display_factory.assert_not_called()
  cluster.logs.close_log.assert_called_once()


def test_egpu_attached_during_dependency_probe_prevents_opening_usb(cluster):
  cluster.policy.side_effect = [True, False]
  cluster.run()
  cluster.display_factory.assert_not_called()
  cluster.pipeline.start.assert_not_called()


def test_selection_change_while_preparing_dependencies_skips_launch(cluster):
  cluster.dependencies.return_value = False
  cluster.run()
  cluster.dependencies.assert_called_once_with(cluster.config)
  cluster.display_factory.assert_not_called()
  cluster.pipeline.start.assert_not_called()
  cluster.logs.close_log.assert_called_once()


def test_configuration_error_still_closes_session_log(cluster, monkeypatch):
  monkeypatch.setattr(sys.modules["openpilot.selfdrive.addon.cluster.cluster_config"], "ClusterConfig", Mock(side_effect=ValueError("bad transport")))
  with pytest.raises(ValueError, match="bad transport"):
    cluster.run()
  cluster.display_factory.assert_not_called()
  cluster.logs.close_log.assert_called_once()


def test_backend_error_still_closes_session_log(cluster, monkeypatch):
  backend = sys.modules["openpilot.selfdrive.addon.cluster.usb_display.main"]
  monkeypatch.setattr(backend, "run_usb_cluster", Mock(side_effect=RuntimeError("backend startup failed")))
  with pytest.raises(RuntimeError, match="backend startup failed"):
    cluster.run()
  cluster.logs.close_log.assert_called_once()


def test_renderer_setup_failure_stops_workers_and_closes_acquired_resources(cluster, monkeypatch):
  cleanup = Mock()
  for name in ("pipeline", "display", "camera", "models"):
    cleanup.attach_mock(getattr(cluster, name).close, name)
  monkeypatch.setattr(cluster.module, "ClusterRenderer", Mock(side_effect=RuntimeError("renderer setup failed")))

  with pytest.raises(RuntimeError, match="renderer setup failed"):
    cluster.run()

  assert cleanup.mock_calls == [call.pipeline(), call.display(), call.camera(), call.models()]


def test_hotplug_stops_workers_without_sending_clear_frame(cluster):
  cluster.policy.side_effect = [True, True, False]
  cluster.run()
  cluster.pipeline.close.assert_called_once()
  cluster.pipeline.push.assert_not_called()
  cluster.display.send_image.assert_not_called()
  cluster.display.close.assert_called_once()
  cluster.camera.close.assert_called_once()
  cluster.models.close.assert_called_once()


def test_usb_readiness_requires_advancing_successful_sends(cluster, monkeypatch):
  cluster.config.fps = 1
  now = [0.0]
  monkeypatch.setattr(cluster.module, "time", SimpleNamespace(monotonic=lambda: now[0]))
  cluster.models.get_health_data.return_value = {}
  cluster.module.ClusterRenderer(cluster.config).last_frame_timings = {}
  cluster.policy.side_effect = [True] * 4 + [False]
  cluster.pipeline.get_stats.side_effect = [{"sent": count} for count in (0, 1, 1, 2)]

  def wait_for_frame(_camera, previous):
    now[0] += 1.0
    return previous

  cluster.module.run_composed_cluster(cluster.config, cluster.display, wait_for_frame=wait_for_frame, check_runtime=lambda: None)
  assert cluster.module.publish_cluster_connection.call_args_list == [
    call("usb", False), call("usb", True), call("usb", False), call("usb", True), call("usb", False),
  ]


def test_network_dispatch_does_not_start_composition_pipeline_or_raw_rgb_camera(cluster, monkeypatch):
  cluster.config.display_transport = "network"
  runner = Mock()
  monkeypatch.setitem(sys.modules, "openpilot.selfdrive.addon.cluster.hdmi_display.network_h264", SimpleNamespace(run_h264_cluster=runner))
  cluster.run()
  runner.assert_called_once_with(cluster.config)
  cluster.display_factory.assert_not_called()
  cluster.pipeline.start.assert_not_called()
  cluster.camera_factory.assert_not_called()
  cluster.logs.close_log.assert_called_once()


def _set_frame_clock(cluster, monkeypatch):
  ticks = [0]
  fps = cluster.config.fps

  def wait(*_args):
    ticks[0] += 1
    return ticks[0]

  monkeypatch.setattr(cluster.module, "time", SimpleNamespace(monotonic=lambda: ticks[0] / fps))
  monkeypatch.setattr(cluster.module, "ClusterFrameClock", lambda _fps: SimpleNamespace(wait=wait))
  monkeypatch.setattr(cluster.module, "ClusterRuntimeMetrics", lambda: SimpleNamespace(sample=lambda _health: None))
  cluster.camera.wait_for_frame.side_effect = wait
  renderer = cluster.module.ClusterRenderer(cluster.config)
  renderer.last_frame_timings = dict.fromkeys(("camera_copy", "snapshot", "path", "hud"), 0.0)
  return renderer


def test_usb_skips_render_and_encode_while_transport_is_full(cluster, monkeypatch):
  renderer = _set_frame_clock(cluster, monkeypatch)
  cluster.policy.side_effect = [True, True, True, False]
  cluster.pipeline.has_render_capacity.side_effect = [False] * 18 + [True, True]

  cluster.run()

  assert renderer.render.call_count == cluster.pipeline.push.call_count == 2
  assert cluster.models.get_health_data.call_count == 20
  cluster.pipeline.has_render_capacity.side_effect = None
  cluster.pipeline.has_render_capacity.return_value = False
  frame_needed = cluster.camera_factory.call_args.kwargs["frame_needed"]
  # Keep one replacement camera image ready even when a short encoder/USB
  # capacity window falls between camera arrivals. The camera itself stops
  # preparing unconsumed images; composition still obeys pipeline capacity.
  assert frame_needed()
  cluster.display.connected = False
  assert not frame_needed()


def test_render_cpu_statistics_exclude_waiting_and_reset_each_window(cluster, monkeypatch):
  renderer = _set_frame_clock(cluster, monkeypatch)
  now, cpu = [0.0], [0.0]
  monkeypatch.setattr(cluster.module, "time", SimpleNamespace(monotonic=lambda: now[0]))
  monkeypatch.setattr(cluster.module, "thread_time", lambda: cpu[0])

  def wait():
    now[0] += 0.05

  monkeypatch.setattr(cluster.module, "ClusterFrameClock", lambda _fps: SimpleNamespace(wait=wait))
  cluster.policy.side_effect = lambda *_args: now[0] < 21.0
  cluster.models.get_health_data.return_value = {}
  cluster.pipeline.get_stats.return_value = dict.fromkeys(("sent", "dropped_raw", "dropped_prepared", "dropped_stale", "send_failures"), 0)
  renderer.last_frame_timings.update(path=0.020, path_cpu=0.003, hud=0.010)

  def render(*_args):
    now[0] += 0.04  # Rendering includes time when the thread is not running.
    cpu[0] += 0.01
    return object()

  renderer.render.side_effect = render
  cluster.run()
  logs = [call.args[0] for call in cluster.module.flog.call_args_list if "[CLUSTER_MAIN_PERF]" in call.args[0]]
  assert len(logs) == 2
  assert all("render_avg=40.0ms" in log and "render_cpu_avg=10.0ms" in log for log in logs)
  assert all("path_avg=20.0ms" in log and "path_cpu_avg=3.0ms" in log for log in logs)


def test_driving_input_fault_limits_rendering_and_camera_preprocessing(cluster, monkeypatch):
  renderer = _set_frame_clock(cluster, monkeypatch)
  cluster.policy.side_effect = [True, True, True, True, False]
  cluster.models.get_health_data.return_value = {
    'onroad_started': True, 'model_seen': True, 'model_age_ms': 1200.0, 'diagnostic_events': (),
  }
  cluster.run()
  assert 0 < renderer.render.call_count <= 10
  assert cluster.pipeline.push.call_count == renderer.render.call_count
  assert cluster.models.get_health_data.call_count == 40
  assert not cluster.camera_factory.call_args.kwargs['frame_needed']()


@pytest.mark.parametrize("transport", ["usb"])
def test_disconnected_display_prepares_only_one_bootstrap_image_per_second(cluster, monkeypatch, transport):
  cluster.config.display_transport = transport
  cluster.config.params.get.return_value = transport
  cluster.display.connected = False
  renderer = _set_frame_clock(cluster, monkeypatch)
  cluster.policy.side_effect = [True, True, True, True, False]

  cluster.run()

  assert renderer.render.call_count == cluster.pipeline.push.call_count == 2
  assert cluster.models.get_health_data.call_count == 40
  frame_needed = cluster.camera_factory.call_args.kwargs["frame_needed"]
  assert not frame_needed()
