import os
from dataclasses import dataclass
from pathlib import Path

from openpilot.selfdrive.addon.cluster.cluster_render_support import IMAGE, LAYOUT


@dataclass(frozen=True, slots=True)
class UsbConfig:
  name: str = "usb"
  width: int = 1920
  height: int = 462
  write_timeout_ms: int = 1000
  max_frame_age_s: float = 0.25
  h264_fps: int = 20
  h264_bitrate: int = 4_666_667  # Match the tested 7 Mbps / 30 Hz USB encoder budget per frame.
  h264_gop: int = 1  # Independent frames avoid persistent USB display decoder artifacts.
  h264_slice_max_bytes: int = 4096
  h264_device: str = "/dev/v4l/by-path/platform-aa00000.qcom_vidc-video-index1"


USB = UsbConfig()


# C4 and the Orange Pi join the same hotspot. C4 listens on every Wi-Fi
# address, and the Orange Pi discovers this port in its current IPv4 subnet.
@dataclass(frozen=True, slots=True)
class NetworkConfig:
  name: str = "network"
  bind_host: str = "0.0.0.0"
  port: int = 9200
  fps: int = 20  # Reuse the hardware camera stream; compose the HUD on the Pi.
  max_fps: int = 60


NETWORK = NetworkConfig()


@dataclass(frozen=True, slots=True)
class DisplayConfig:
  transport: str = USB.name
  rotate_180: bool = False
  status_interval_s: int = 10
  min_fps: int = 1
  border_size: int = LAYOUT.border_px


DISPLAY = DisplayConfig()


def selected_transport(params):
  return params.get("ClusterDisplayTransport") or DISPLAY.transport


class ClusterConfig:
  def __init__(self):
    from openpilot.common.params import Params
    from openpilot.common.swaglog import cloudlog

    cloudlog.info("Loading Lightweight Cluster Configuration...")

    self.params = Params()
    self.display_transport = selected_transport(self.params)
    if self.display_transport == NETWORK.name:
      from openpilot.selfdrive.addon.cluster.hdmi_display.orange_pi.hdmi_profiles import PROFILE, normalize_hdmi_profile
      self.hdmi_profile = normalize_hdmi_profile(self.params.get("ClusterHdmiProfile"))
      profile = PROFILE.sizes[self.hdmi_profile]
      self.width, self.height = profile["width"], profile["height"]
      # Keep the cluster cadence independent of the C4 UI's FPS override.
      try:
        fps = int(os.getenv("CLUSTER_FPS", NETWORK.fps))
      except ValueError:
        fps = NETWORK.fps
        cloudlog.warning(f"Invalid CLUSTER_FPS, using {fps} fps")
      self.fps = min(max(fps, DISPLAY.min_fps), NETWORK.max_fps)
    elif self.display_transport == USB.name:
      self.width, self.height = USB.width, USB.height
      self.fps = USB.h264_fps
    else:
      raise ValueError(f"Unsupported cluster display transport: {self.display_transport}")
    self.status_interval_frames = self.fps * DISPLAY.status_interval_s
    self.border_size = DISPLAY.border_size
    self.content_width = self.width - self.border_size * 2
    self.content_height = self.height - self.border_size * 2
    self.side_panel_width = self.content_height // LAYOUT.rows
    self.camera_panel_width = self.content_width - self.side_panel_width * LAYOUT.side_columns
    self.camera_panel_height = self.content_height
    self.camera_contrast = IMAGE.camera_contrast

    self.usb_write_timeout_ms = USB.write_timeout_ms
    self.usb_max_frame_age = USB.max_frame_age_s
    self.usb_h264_fps = USB.h264_fps
    self.usb_h264_bitrate = USB.h264_bitrate
    self.usb_h264_gop = USB.h264_gop
    self.usb_h264_slice_max_bytes = USB.h264_slice_max_bytes
    self.usb_h264_device = USB.h264_device

    self.network_bind_host = NETWORK.bind_host
    self.network_port = NETWORK.port

    self.BASEDIR = Path(__file__).resolve().parents[3]
    self.font_bold = os.path.join(self.BASEDIR, "selfdrive", "assets", "fonts", "NotoSansKR-Bold.ttf")
    self.font_regular = self.font_bold

    self.is_metric = self.params.get_bool("IsMetric")
    self.rotate_180 = DISPLAY.rotate_180

    self.speed_unit = "km/h" if self.is_metric else "mph"

    cloudlog.info(
      f"Cluster Config Loaded: {self.width}x{self.height} @ {self.fps}fps, Unit: {self.speed_unit}, "
      + f"Rotate 180: {self.rotate_180}, Transport: {self.display_transport}, Codec: H.264",
    )
