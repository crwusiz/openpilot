"""Dashboard and cluster peers share one set of hardware encoder controls."""
import asyncio
import importlib.util
from pathlib import Path
import sys
import threading
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest


def load_device(name, monkeypatch, params):
  monkeypatch.setitem(sys.modules, "openpilot.common.params", SimpleNamespace(Params=lambda: params))
  spec = importlib.util.spec_from_file_location(name, Path(__file__).parents[1] / "device" / (name + ".py"))
  module = importlib.util.module_from_spec(spec)
  spec.loader.exec_module(module)
  return module


def test_paused_manual_quality_is_applied_once_on_resume(monkeypatch):
  params = Mock()
  params.get.return_value = 750_000
  module = load_device("bitrate", monkeypatch, params)
  controller = module.LivestreamBitrateController(Mock(), params, enabled=False)
  controller.set_quality("high")
  controller.set_quality("low")
  params.put.assert_not_called()
  controller.enable(True)
  controller.enable(True)
  controller.enable(False)
  controller.set_quality("auto")
  controller.enable(True)
  params.put.assert_called_once_with("LivestreamEncoderBitrate", 500_000)


@pytest.mark.parametrize("connected", [False, True])
def test_auto_bitrate_does_not_overwrite_active_cluster(monkeypatch, connected):
  params = Mock()
  params.get.return_value = 1_500_000
  module = load_device("bitrate", monkeypatch, params)
  monkeypatch.setattr(module, "get_connected_pi_ip", lambda: "192.0.2.1" if connected else None)
  controller = module.LivestreamBitrateController(Mock(), params)
  controller.sample_interval = 0
  controller._sample = Mock(side_effect=[0] * controller.up_samples + [asyncio.CancelledError()])
  with pytest.raises(asyncio.CancelledError):
    asyncio.run(controller.run())
  if connected:
    params.put.assert_not_called()
  else:
    params.put.assert_called_once_with("LivestreamEncoderBitrate", controller.bitrates[-1])


def test_dashboard_restarts_at_current_rate_after_pi_handoff(monkeypatch):
  params = Mock()
  params.get.side_effect = [1_500_000, 500_000]
  module = load_device("bitrate", monkeypatch, params)
  monkeypatch.setattr(module, "get_connected_pi_ip", Mock(side_effect=[None] * 4 + ["192.0.2.1"] + [None] * 5))
  controller = module.LivestreamBitrateController(Mock(), params)
  controller.sample_interval = 0
  controller._sample = Mock(side_effect=[0] * 10 + [asyncio.CancelledError()])
  with pytest.raises(asyncio.CancelledError):
    asyncio.run(controller.run())
  params.put.assert_called_once_with("LivestreamEncoderBitrate", 1_500_000)


@pytest.fixture
def camera(monkeypatch):
  params, messages = Mock(), Mock()

  class Track:
    def __init__(self, camera_type, dt):
      self.readyState, self._clock_rate = "live", 90000

    def stop(self):
      self.readyState = "ended"

    def log_debug(self, *args):
      pass

  monkeypatch.setitem(sys.modules, "teleoprtc.tracks", SimpleNamespace(TiciVideoStreamTrack=Track))
  monkeypatch.setitem(sys.modules, "openpilot.cereal", SimpleNamespace(messaging=messages))
  monkeypatch.setitem(sys.modules, "openpilot.common.realtime", SimpleNamespace(DT_MDL=0.05))
  video = load_device("video", monkeypatch, params)
  track = video.LiveStreamVideoStreamTrack("driver", video_enabled=False)
  messages.recv_one_or_none.return_value = SimpleNamespace(which=lambda: "frame", frame=SimpleNamespace(
    idx=SimpleNamespace(flags=8), header=b"header", data=b"frame"))
  return track, params, messages


def test_disabled_video_defers_subscription_and_each_requested_idr_is_acknowledged_once(camera):
  track, params, messages = camera
  track.switch_camera("wideRoad")
  track.request_keyframe()
  messages.sub_sock.assert_not_called()
  params.put.assert_not_called()
  track.enable(True)
  track.enable(True)
  messages.sub_sock.assert_called_once_with("livestreamWideRoadEncodeData", conflate=True)
  assert bytes(asyncio.run(track.recv())) == b"headerframe"
  assert not track.waiting_for_keyframe
  params.put.reset_mock()
  track.request_keyframe()
  assert track.waiting_for_keyframe
  asyncio.run(track.recv())
  asyncio.run(track.recv())
  assert params.put.call_args_list == [call("LivestreamRequestKeyframe", True, block=False),
                                       call("LivestreamRequestKeyframe", False, block=False)]


def test_native_pli_writes_only_on_the_sender_and_is_discarded_on_pause(camera):
  track, params, _ = camera
  track.enable(True)
  asyncio.run(track.recv())
  params.put.reset_mock()
  sender = threading.get_ident()
  writers = []
  params.put.side_effect = lambda *args, **kwargs: writers.append(threading.get_ident())

  def request_twice():
    track.request_keyframe()
    track.request_keyframe()

  asyncio.run(asyncio.to_thread(request_twice))
  params.put.assert_not_called()
  asyncio.run(track.recv())
  assert writers == [sender, sender]
  assert params.put.call_args_list == [call("LivestreamRequestKeyframe", True, block=False),
                                       call("LivestreamRequestKeyframe", False, block=False)]
  asyncio.run(asyncio.to_thread(request_twice))
  track.enable(False)
  track.enable(True)
  asyncio.run(track.recv())
  params.put.assert_called_with("LivestreamRequestKeyframe", False, block=False)
  track.stop()
  track.request_keyframe()
  assert writers == [sender, sender, sender]
