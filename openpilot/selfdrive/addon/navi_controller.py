#!/usr/bin/env python3
import json
import select
import signal
import sys
import threading
import time
import socket
import fcntl
import struct
from dataclasses import dataclass, field
import numpy as np
import logging
import math

from collections import Counter, deque
from threading import Thread
from typing import TYPE_CHECKING

from openpilot.cereal import messaging
from openpilot.common.realtime import Ratekeeper
from openpilot.common.constants import UnitConverter
from openpilot.common.logging_extra import queued_file_logging
from openpilot.selfdrive.addon.navi_helpers import (
  CAMERA_SOURCE, ROAD_EVENT, CameraDistanceTracker,
  camera_limit_active, camera_limit_distance, rear_camera_hold_active,
)

if TYPE_CHECKING:
  from typing import Protocol
  from openpilot.cereal import custom

  class _NaviEvent(Protocol):
    valid: bool
    logMonoTime: int
    naviData: custom.NaviData


@dataclass(frozen=True, slots=True)
class DebugConfig:
  log_path: str = "/data/log/navi_debug.log"
  udp_interval_s: float = 5.0
  road_duplicate_interval_s: float = 1.0
  event_interval_s: float = 1.0


DEBUG = DebugConfig()


@dataclass(frozen=True, slots=True)
class UdpConfig:
  service_message: bytes = b"EON:ROAD_LIMIT_SERVICE:v2"
  broadcast_port: int = 2899
  receive_port: int = 3843
  car_state_port: int = 3847
  listen_host: str = "0.0.0.0"
  car_state_host: str = "127.0.0.1"
  interface: bytes = b"wlan0"
  buffer_size: int = 2048
  timeout_s: float = 6.0
  poll_timeout_s: float = 1.0
  broadcast_interval_s: float = 5.0
  address_refresh_cycles: int = 10

  @property
  def timeout_ns(self) -> int:
    return int(self.timeout_s * 1e9)


UDP = UdpConfig()


@dataclass(frozen=True, slots=True)
class PacketConfig:
  data_fields: frozenset[str] = frozenset({"active", "road_limit", "traffic_signal"})
  road_int_fields: frozenset[str] = frozenset({
    "road_limit_speed", "cam_type", "cam_limit_speed_left_dist", "cam_limit_speed",
    "section_limit_speed", "section_left_dist", "section_avg_speed",
  })
  road_bool_fields: frozenset[str] = frozenset({"is_highway", "section_adjust_speed"})
  traffic_bool_fields: frozenset[str] = frozenset({"isGreenLightOn", "isLeftLightOn", "isRedLightOn"})
  traffic_int_fields: frozenset[str] = frozenset({"greenLightRemainTime", "leftLightRemainTime", "redLightRemainTime", "distance"})
  int16_min: int = -32768
  int16_max: int = 32767
  float32_max: float = float(np.finfo(np.float32).max)
  cam_speed_factor_max: float = 10.0
  road_fields: frozenset[str] = field(init=False)

  def __post_init__(self):
    object.__setattr__(self, "road_fields", self.road_int_fields | self.road_bool_fields | {
      "current_road_name", "cam_speed_factor", "cam_rear_hold_dist", "cam_distance_age", "cam_distance_id", "section_left_time",
    })


PACKET = PacketConfig()


@dataclass(frozen=True, slots=True)
class PublishConfig:
  rate_hz: int = 10
  speed_window_samples: int = 3


PUBLISH = PublishConfig()


@dataclass(frozen=True, slots=True)
class CameraConfig:
  section_start_types: tuple[int, ...] = (2, 86, 88)
  speed_factor_min: float = 1.0
  speed_factor_max: float = 1.1
  highway_limits: tuple[int, ...] = (40, 120)
  road_limits: tuple[int, ...] = (20, 100)
  tight_zone_min_limit: int = 10
  safe_time_s: float = 8.0
  tight_safe_time_s: float = 4.0
  approach_time_s: float = 18.0
  tight_approach_time_s: float = 10.0
  min_approach_distance_m: float = 150.0
  tight_min_approach_distance_m: float = 60.0
  closer_jump_time_s: float = 6.0
  closer_jump_min_m: float = 1.0
  farther_jump_time_s: int = 3
  farther_jump_min_m: float = 20.0
  decel_exponent: float = 0.6


CAMERA = CameraConfig()


@dataclass(frozen=True, slots=True)
class SectionConfig:
  end_distance_m: int = 10
  speed_error_gain: float = 0.5
  adjustment_start_distance_m: int = 500
  adjustment_gain_per_m: float = 0.002


SECTION = SectionConfig()


@dataclass(frozen=True, slots=True)
class StockCameraConfig:
  safe_time_s: float = 8.0
  decel_mps2: float = 1.2
  max_target_speed_clu: float = 255.0


STOCK_CAMERA = StockCameraConfig()

terminate_flag = threading.Event()

log = logging.getLogger("navi")
log.setLevel(logging.DEBUG)
log.propagate = False
log.addHandler(logging.NullHandler())


def navi_debug_logging():
  return queued_file_logging(log, DEBUG.log_path, mode="a")


class NaviServer:
  def __init__(self, start_broadcast=True, *, transition_log=None):
    self.json_road_limit = None
    self.json_traffic_signal = None
    self.active = 0
    self.last_updated = 0
    self.last_updated_active = 0
    self.last_updated_traffic_signal = 0
    self.last_road_log_time = 0.0
    self.last_road_log_addr = None
    self.lock = threading.Lock()
    self.remote_addr = None
    self.last_camera_source_id = 0
    self.source_generation = 0
    self._udp_log_counts = Counter()
    self._udp_log_rejections = Counter()
    self._udp_log_at = 0.0
    self._udp_log_state = None
    self._transition_log = transition_log

    if start_broadcast:
      Thread(target=self.broadcast_thread, daemon=True).start()

  @staticmethod
  def get_broadcast_address():
    try:
      with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        ip = fcntl.ioctl(
          s.fileno(),
          0x8919,  # Linux SIOCGIFBRDADDR
          struct.pack('256s', UDP.interface)
        )[20:24]
        return socket.inet_ntoa(ip)
    except Exception as e:
      log.debug(f"Failed to get broadcast address: {e}")
      return None

  def broadcast_thread(self):
    broadcast_address = None
    frame = 0

    try:
      with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        while not terminate_flag.is_set():
          try:
            if broadcast_address is None or frame % UDP.address_refresh_cycles == 0:
              broadcast_address = self.get_broadcast_address()

            with self.lock:
              remote_addr = self.remote_addr
            if broadcast_address is not None and remote_addr is None:
              log.debug(f"Broadcasting to {broadcast_address}")
              subnet = socket.inet_aton(broadcast_address)[:-1]
              for i in range(1, 255):
                new_ip = subnet + bytes([i])
                address = (socket.inet_ntoa(new_ip), UDP.broadcast_port)
                sock.sendto(UDP.service_message, address)
          except Exception as e:
            log.debug(f"Error in broadcast loop: {e}")

          time.sleep(UDP.broadcast_interval_s)
          frame += 1
    except OSError:
      log.exception("Broadcast thread exited with error")

  def send_sdp(self, sock):
    try:
      with self.lock:
        remote_addr = self.remote_addr
      if remote_addr:
        sock.sendto(UDP.service_message, (remote_addr[0], UDP.broadcast_port))
    except Exception as e:
      log.debug(f"Failed to send SDP: {e}")

  @staticmethod
  def _valid_road_limit(road_limit):
    if not isinstance(road_limit, dict):
      return False

    for key, value in road_limit.items():
      if value is None:
        return False
      if key in PACKET.road_bool_fields:
        if not isinstance(value, bool):
          return False
      elif key == "current_road_name":
        if not isinstance(value, str):
          return False
        try:
          value.encode("utf-8")
        except UnicodeEncodeError:
          return False
      elif key in ("cam_speed_factor", "cam_rear_hold_dist", "cam_distance_age"):
        maximum = PACKET.cam_speed_factor_max if key == "cam_speed_factor" else PACKET.float32_max
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= maximum:
          return False
      elif key == "cam_distance_id":
        if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= CAMERA_SOURCE.id_max:
          return False
      elif key in PACKET.road_int_fields:
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not PACKET.int16_min <= value <= PACKET.int16_max:
          return False

    return True

  @staticmethod
  def _valid_traffic_signal(traffic):
    if not isinstance(traffic, dict):
      return False
    for key, value in traffic.items():
      if key in PACKET.traffic_bool_fields and not isinstance(value, bool):
        return False
      if key in PACKET.traffic_int_fields:
        if (isinstance(value, bool) or not isinstance(value, (int, float)) or
            not PACKET.int16_min <= value <= PACKET.int16_max or value != int(value)):
          return False
    return True

  def _last_contact(self):
    # Some senders deliver road or signal data before the first heartbeat.
    return self.last_updated_active or max(self.last_updated, self.last_updated_traffic_signal)

  def _update_navigation(self, packet, remote_addr):
    received_at = time.monotonic()
    with self.lock:
      if self.remote_addr is None or self.remote_addr[0] != remote_addr[0] or received_at - self._last_contact() > UDP.timeout_s:
        self.last_camera_source_id = 0
        self.source_generation += 1
        self.active = 0
        self.json_road_limit = None
        self.json_traffic_signal = None
        self.last_updated = self.last_updated_active = self.last_updated_traffic_signal = 0
      source_id = packet.get('road_limit', {}).get('cam_distance_id', 0)
      if source_id and source_id < self.last_camera_source_id:
        log.debug(f"Ignoring reordered camera sample: {source_id} < {self.last_camera_source_id}")
        return False
      self.last_camera_source_id = max(source_id, self.last_camera_source_id)
      self.remote_addr = remote_addr

      if 'active' in packet:
        self.active = int(packet['active'])
        self.last_updated_active = received_at

      if 'road_limit' in packet:
        road_limit = packet['road_limit']
        if (road_limit != self.json_road_limit or remote_addr != self.last_road_log_addr or
            received_at - self.last_road_log_time >= DEBUG.road_duplicate_interval_s):
          log.debug("[3843 RECV] %s", road_limit)
          self.last_road_log_time = received_at
          self.last_road_log_addr = remote_addr
        self.json_road_limit = road_limit
        self.last_updated = received_at

      if 'traffic_signal' in packet:
        self.json_traffic_signal = packet['traffic_signal']
        self.last_updated_traffic_signal = received_at
    return True

  def udp_recv(self, sock):
    result = ""
    packet_size = 0
    json_obj = None
    try:
      ready = select.select([sock], [], [], UDP.poll_timeout_s)
      ret = bool(ready[0])
      if ret:
        result = "receive_error"
        data, remote_addr = sock.recvfrom(UDP.buffer_size)
        packet_size = len(data)
        result = "invalid_json"
        json_obj = json.loads(data.decode())
        if not isinstance(json_obj, dict):
          result = "invalid_root"
          raise ValueError("navi packet must be a JSON object")
        if PACKET.data_fields.isdisjoint(json_obj):
          result = "unrecognized_packet"
          return False
        if 'active' in json_obj:
          active = json_obj['active']
          if isinstance(active, bool) or not isinstance(active, int) or not 0 <= active <= PACKET.int16_max:
            result = "invalid_active"
            raise ValueError(f"active must be an integer between 0 and {PACKET.int16_max}")
        if 'road_limit' in json_obj:
          result = "invalid_road_limit"
          if not self._valid_road_limit(json_obj['road_limit']):
            raise ValueError("invalid road_limit payload")
        if 'traffic_signal' in json_obj and not self._valid_traffic_signal(json_obj['traffic_signal']):
          result = "invalid_traffic_signal"
          raise ValueError("invalid traffic_signal payload")

        result = "processing_error"
        if not self._update_navigation(json_obj, remote_addr):
          result = "reordered"
          return False
        result = "accepted"

    except Exception as e:
      ret = False
      log.debug(f"Exception in udp_recv: {e}")
    finally:
      if result:
        self._record_udp_diagnostics(json_obj, packet_size, result)

    return ret

  def _record_udp_diagnostics(self, packet, packet_size, result):
    packet = packet if isinstance(packet, dict) else {}
    road = packet.get("road_limit")
    road_fields = set(road) if isinstance(road, dict) else set()
    with self.lock:
      counts = self._udp_log_counts
      # Count unexpected fields without recording their names or values.
      counts["extra_root_fields"] += len(packet.keys() - PACKET.data_fields)
      counts["extra_road_fields"] += len(road_fields - PACKET.road_fields)
      counts["at_buffer_limit"] += packet_size == UDP.buffer_size
      if result == "accepted":
        counts["accepted"] += 1
        counts["heartbeat"] += "active" in packet
        counts["inactive_heartbeat"] += packet.get("active") == 0
        counts["road_limit"] += "road_limit" in packet
        counts["empty_road_limit"] += road == {}
        counts["source_age_packets"] += "cam_distance_age" in road_fields
        counts["source_id_packets"] += "cam_distance_id" in road_fields
      else:
        self._udp_log_rejections[result] += 1

  def log_udp_diagnostics(self, now, *, connected, road_present, road_at, heartbeat_at,
                          source_age, source_expired, active):
    with self.lock:
      old_connected, old_road_present, old_source_expired, old_active = self._udp_log_state or (False, False, False, False)
      gap = (old_connected and not connected) or (old_road_present and not road_present)
      link_restored = (connected and not old_connected) or (road_present and not old_road_present)
      expiry_changed = old_source_expired != source_expired
      active_changed = old_active != bool(active)
      counts = self._udp_log_counts
      rejected = self._udp_log_rejections
      transition = gap or link_restored or expiry_changed or active_changed
      if not transition:
        relevant = connected or road_present or counts["accepted"] or rejected
        if not relevant or now - self._udp_log_at < DEBUG.udp_interval_s:
          return
      event = "sample"
      if gap:
        event = "gap"
      elif link_restored:
        event = "started" if self._udp_log_state is None else "recovered"
      elif expiry_changed:
        event = "source_expired" if source_expired else "source_expiry_cleared"
      elif active_changed:
        event = "active_changed"
      if transition:
        self._udp_log_state = (connected, road_present, source_expired, bool(active))
      self._udp_log_at = now
      self._udp_log_counts = Counter()
      self._udp_log_rejections = Counter()

    fields = {
      "event": event,
      "accepted": counts["accepted"],
      "heartbeat": counts["heartbeat"],
      "road_limit": counts["road_limit"],
      "empty_road_limit": counts["empty_road_limit"],
      "source_age_packets": counts["source_age_packets"],
      "source_id_packets": counts["source_id_packets"],
      "extra_root_fields": counts["extra_root_fields"],
      "extra_road_fields": counts["extra_road_fields"],
      "at_buffer_limit": counts["at_buffer_limit"],
      "rejected": sum(rejected.values()),
      "reject_reasons": ",".join(f"{reason}:{count}" for reason, count in sorted(rejected.items())) or "-",
      "connected": int(connected),
      "road_present": int(road_present),
      "road_age_s": f"{max(now - road_at, 0.0):.2f}" if road_at else "-",
      "heartbeat_age_s": f"{max(now - heartbeat_at, 0.0):.2f}" if heartbeat_at else "-",
      "source_age_s": f"{source_age:.2f}" if source_age is not None else "-",
      "source_expired": int(source_expired),
      "published_active": active,
      "inactive_heartbeat": counts["inactive_heartbeat"],
    }
    summary = " ".join(f"{key}={value}" for key, value in fields.items())
    log.debug("[NAVI UDP] %s", summary)
    # The driving summary only retains recent messages. Keep link transitions
    # in the rlog so a sender stop can be distinguished from a timeout later.
    if transition and self._transition_log is not None:
      self._transition_log(f"[NAVI UDP] {summary}")

  def check(self):
    now = time.monotonic()
    with self.lock:
      if now - self.last_updated > UDP.timeout_s:
        self.json_road_limit = None
      if now - self.last_updated_traffic_signal > UDP.timeout_s:
        self.json_traffic_signal = None

      if now - self._last_contact() > UDP.timeout_s:
        self.json_road_limit = None
        self.json_traffic_signal = None
        self.active = 0
        self.remote_addr = None
        self.last_camera_source_id = 0

  def get_limit_val(self, key, default=None):
    value = self.get_json_val(self.json_road_limit, key, default)
    return int(value) if key in PACKET.road_int_fields and value is not None else value

  def get_ts_val(self, key, default=None):
    return self.get_json_val(self.json_traffic_signal, key, default)

  @staticmethod
  def get_json_val(json_data, key, default=None):
    if json_data is None:
      return default
    return json_data.get(key, default)


def publish_thread(server):
  sm = messaging.SubMaster(['carState'])
  navi_sock = messaging.pub_sock('naviData')
  rk = Ratekeeper(PUBLISH.rate_hz, print_delay_threshold=None)
  v_ego_q = deque(maxlen=PUBLISH.speed_window_samples)
  car_state_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)

  distance_tracker = CameraDistanceTracker()
  last_source_generation = None

  while not terminate_flag.is_set():
    now = time.monotonic()
    server.check()
    sm.update(0)
    dat = messaging.new_message('naviData', valid=True)
    navi = dat.naviData

    with server.lock:
      navi.active = server.active
      navi.roadLimitSpeed = server.get_limit_val("road_limit_speed", 0)
      navi.isHighway = server.get_limit_val("is_highway", False)
      navi.camType = server.get_limit_val("cam_type", 0)
      raw_camera_distance = float(server.get_json_val(server.json_road_limit, "cam_limit_speed_left_dist", 0))
      navi.camLimitSpeed = server.get_limit_val("cam_limit_speed", 0)
      navi.camRearHoldDist = server.get_limit_val("cam_rear_hold_dist", 0.0)
      source_age = server.get_limit_val("cam_distance_age", 0.0)
      navi.camDistanceId = server.get_limit_val("cam_distance_id", 0)
      navi.sectionLimitSpeed = server.get_limit_val("section_limit_speed", 0)
      navi.sectionLeftDist = server.get_limit_val("section_left_dist", 0)
      navi.sectionAvgSpeed = server.get_limit_val("section_avg_speed", 0)
      navi.sectionAdjustSpeed = server.get_limit_val("section_adjust_speed", False)
      navi.camSpeedFactor = server.get_limit_val("cam_speed_factor", 1.0)
      navi.currentRoadName = server.get_limit_val("current_road_name", "")
      last_updated = server.last_updated
      last_updated_active = server.last_updated_active
      road_present = server.json_road_limit is not None
      connected = server.remote_addr is not None
      source_generation = server.source_generation

      ts = {
        'isGreenLightOn': server.get_ts_val("isGreenLightOn", False),
        'isLeftLightOn': server.get_ts_val("isLeftLightOn", False),
        'isRedLightOn': server.get_ts_val("isRedLightOn", False),
        'greenLightRemainTime': server.get_ts_val("greenLightRemainTime", 0),
        'leftLightRemainTime': server.get_ts_val("leftLightRemainTime", 0),
        'redLightRemainTime': server.get_ts_val("redLightRemainTime", 0),
        'distance': server.get_ts_val("distance", 0)
      }
      navi.ts = ts

    if sm.updated['carState']:
      current_v_ego = sm['carState'].vEgo
      v_ego_q.append(current_v_ego)

      try:
        data_in_bytes = struct.pack('!f', current_v_ego)
        car_state_sock.sendto(data_in_bytes, (UDP.car_state_host, UDP.car_state_port))
      except Exception as e:
        log.debug(f"Failed to send carState UDP: {e}")

    v_ego = sum(v_ego_q) / len(v_ego_q) if v_ego_q else 0.

    t_since_last_update = max(now - last_updated, 0.0)
    if not connected or source_generation != last_source_generation:
      distance_tracker.reset()
    last_source_generation = source_generation
    camera_distance, camera_age, camera_valid = distance_tracker.update(
      raw_camera_distance, navi.camType, navi.camLimitSpeed, navi.camRearHoldDist, source_age,
      navi.camDistanceId, last_updated, now, v_ego,
    )
    navi.camDistanceAge = min(camera_age, PACKET.float32_max)
    navi.camLimitSpeedLeftDist = int(min(max(camera_distance, PACKET.int16_min), PACKET.int16_max))
    navi.camLimitSpeedLeftDistPrecise = camera_distance
    if not camera_valid:
      navi.camLimitSpeed = 0
      navi.camRearHoldDist = 0.0
    source_expired = navi.camType in CAMERA_SOURCE.rear_types and navi.camDistanceId > 0 and camera_age >= CAMERA_SOURCE.timeout_s
    if source_expired:
      # This age belongs to the whole GuidanceData, including the section and road limits.
      navi.active = 0
      navi.roadLimitSpeed = 0
      navi.currentRoadName = ""
      navi.sectionLimitSpeed = 0
      navi.sectionLeftDist = 0
      navi.sectionAvgSpeed = 0
      navi.sectionAdjustSpeed = False
    if navi.sectionLeftDist > 0:
      navi.sectionLeftDist = int(max(navi.sectionLeftDist - t_since_last_update * v_ego, 0))

    navi_sock.send(dat.to_bytes())
    server.log_udp_diagnostics(
      now, connected=connected, road_present=road_present, road_at=last_updated, heartbeat_at=last_updated_active,
      source_age=camera_age if navi.camDistanceId > 0 else None, source_expired=source_expired, active=navi.active,
    )
    rk.keep_time()

  car_state_sock.close()


def main():
  from openpilot.common.swaglog import cloudlog

  try:
    with open(DEBUG.log_path, "w") as f:
      f.write(f"=== Navi Session Started at {time.strftime('%Y-%m-%d %H:%M:%S')} ===\n")
  except OSError:
    pass

  with navi_debug_logging():
    server = NaviServer(transition_log=cloudlog.info)
    Thread(target=publish_thread, args=[server], daemon=True).start()

    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
      try:
        sock.bind((UDP.listen_host, UDP.receive_port))
        sock.setblocking(True)
        while not terminate_flag.is_set():
          server.udp_recv(sock)
          server.send_sdp(sock)
      except OSError:
        log.exception("UDP Server encountered a critical error")


class SpeedLimiter:
  def __init__(self):
    self.cam_decel = False
    self.sec_decel = False
    self.stock_decel = False
    self.started_dist = 0
    self.started_speed = 0
    self.last_limit_speed_left_dist = 0
    self.last_road_name = ""
    self.school_zone_limit_kph = 0

    self.sock = messaging.sub_sock("naviData", conflate=True)
    self.naviData = None
    self.conv = UnitConverter()

    self._init_time = time.monotonic()
    self._navi_expires_ns = 0
    self._first_navidata_logged = False
    self._last_reset_log_msg = None
    self._last_log_time: dict[str, float] = {}
    log.info("SpeedLimiter initialized, waiting for first naviData...")

  @classmethod
  def instance(cls):
    if not hasattr(cls, "_instance"):
      cls._instance = cls()
    return cls._instance

  def recv(self):
    dat: _NaviEvent | None
    try:
      dat = messaging.recv_one_or_none(self.sock)
    except Exception as e:
      log.debug(f"Messaging receive error: {e}")
      dat = None

    now_ns = time.monotonic_ns()
    expired = now_ns > self._navi_expires_ns
    if dat is not None and (not dat.valid or not 0 <= now_ns - dat.logMonoTime <= UDP.timeout_ns):
      dat = None
      expired = True
    if self.naviData is not None and expired:
      self.naviData = None
      self._reset_navigation_state()
    if dat is None:
      return

    was_active = self.naviData is not None and self.naviData.active > 0
    self._navi_expires_ns = dat.logMonoTime + UDP.timeout_ns
    self.naviData = dat.naviData
    if was_active and self.naviData.active <= 0:
      self._reset_navigation_state()
    if not self._first_navidata_logged:
      log.info(f"first naviData received ({time.monotonic() - self._init_time:.1f}s after SpeedLimiter init)")
      self._first_navidata_logged = True

  def get_active(self):
    if self.naviData is not None:
      return self.naviData.active
    return 0

  def get_road_limit_speed(self):
    if self.naviData is not None:
      return self.naviData.roadLimitSpeed
    return 0

  def get_section_limit_speed(self):
    if self.naviData is not None:
      return self.naviData.sectionLimitSpeed, self.naviData.sectionLeftDist
    return 0, 0

  def get_camera_limit_active(self):
    if self.naviData is None:
      return False
    camera_active = camera_limit_active(self.naviData)
    section_active = self.naviData.sectionLimitSpeed > 0 and self.naviData.sectionLeftDist > 0
    return camera_active or section_active

  def get_in_school_zone(self):
    return self.school_zone_limit_kph > 0

  def get_school_zone_limit_speed(self):
    return self.school_zone_limit_kph

  def _reset_camera_decel(self):
    self.cam_decel = False
    self.started_dist = 0
    self.started_speed = 0
    self.last_limit_speed_left_dist = 0

  def _reset_decel_states(self):
    self._reset_camera_decel()
    self.sec_decel = False
    self.stock_decel = False

  def _reset_navigation_state(self):
    self._reset_decel_states()
    self.school_zone_limit_kph = 0
    self.last_road_name = ""

  def _log_reset(self, msg):
    if msg != self._last_reset_log_msg:
      log.debug(msg)
      self._last_reset_log_msg = msg

  def _log_throttled(self, key, msg, *args, force=False):
    now = time.monotonic()
    last = self._last_log_time.get(key, -math.inf)
    if force or now - last >= DEBUG.event_interval_s:
      log.debug(msg, *args)
      self._last_log_time[key] = now

  def get_max_speed(self, cluster_speed_clu):
    default_return_value = (0, False)
    self.stock_decel = False

    if self.naviData is None:
      self._reset_decel_states()
      return default_return_value

    try:
      navi_data = self.naviData
      is_highway = navi_data.isHighway
      cam_type = int(navi_data.camType)
      cam_limit_speed_left_dist = camera_limit_distance(navi_data)
      cam_limit_speed = navi_data.camLimitSpeed
      section_limit_speed = navi_data.sectionLimitSpeed
      section_left_dist = navi_data.sectionLeftDist
      section_avg_speed = navi_data.sectionAvgSpeed
      section_adjust_speed = navi_data.sectionAdjustSpeed
      cam_speed_factor = min(max(navi_data.camSpeedFactor, CAMERA.speed_factor_min), CAMERA.speed_factor_max)

      min_limit, max_limit = CAMERA.highway_limits if is_highway else CAMERA.road_limits

      is_school_zone_start = (cam_type == ROAD_EVENT.school_zone_start)
      is_school_zone_end = (cam_type == ROAD_EVENT.school_zone_end)
      is_speed_bump = (cam_type == ROAD_EVENT.speed_bump)

      if is_speed_bump or is_school_zone_start:
        min_limit = CAMERA.tight_zone_min_limit

      has_camera_limit = camera_limit_active(navi_data)
      was_in_school_zone = self.get_in_school_zone()
      # Expiry clears speed/distance but can leave the start marker's type.
      # It must not re-enter a zone after a road change has ended it.
      if is_school_zone_start and has_camera_limit and min_limit <= cam_limit_speed <= max_limit:
        if not was_in_school_zone:
          log.info(f"school zone ENTER: limit={cam_limit_speed}, dist={cam_limit_speed_left_dist}")
        self.school_zone_limit_kph = cam_limit_speed
      elif is_school_zone_end and was_in_school_zone:
        log.info("school zone EXIT")
        self.school_zone_limit_kph = 0

      current_road_name = str(getattr(navi_data, "currentRoadName", "") or "")

      # The previous road belongs to an existing zone. A newly received start
      # marker may establish a zone on a different road in this same frame.
      if self.get_in_school_zone() and was_in_school_zone:
        road_changed = self.last_road_name and current_road_name and current_road_name != self.last_road_name
        # An unnamed speed bump may be inside the last known school zone.
        unnamed_bump = is_speed_bump and not current_road_name
        new_camera = not (is_school_zone_start or is_school_zone_end or unnamed_bump) and has_camera_limit
        if road_changed or new_camera:
          log.info("school zone FORCED EXIT (road changed or new cam detected)")
          self.school_zone_limit_kph = 0
        elif not current_road_name:
          current_road_name = self.last_road_name

      if is_speed_bump:
        self._log_throttled("bump_event", "speed bump event: cam_limit_speed=%s, dist=%s", cam_limit_speed, cam_limit_speed_left_dist)

      if is_school_zone_start:
        self._log_throttled("school_zone_event", "school zone start event: cam_limit_speed=%s, dist=%s", cam_limit_speed, cam_limit_speed_left_dist)

      if cam_type in CAMERA_SOURCE.rear_types:
        self._log_throttled(
          "rear_camera_event",
          "rear camera event: cam_type=%s (%s), cam_limit_speed=%s, dist=%s",
          cam_type, CAMERA_SOURCE.rear_types[cam_type], cam_limit_speed, cam_limit_speed_left_dist,
        )

      if has_camera_limit:
        self.sec_decel = False
        cluster_speed_ms = self.conv.clu_to_ms(cluster_speed_clu)

        tight_zone = is_speed_bump or is_school_zone_start
        safe_time = CAMERA.tight_safe_time_s if tight_zone else CAMERA.safe_time_s
        approach_time = CAMERA.tight_approach_time_s if tight_zone else CAMERA.approach_time_s
        min_approach_distance = CAMERA.tight_min_approach_distance_m if tight_zone else CAMERA.min_approach_distance_m
        safe_dist = cluster_speed_ms * safe_time
        starting_dist = max(cluster_speed_ms * approach_time, min_approach_distance)

        # Legacy camera distance is published in whole metres; its rounding
        # must not restart the approach when the speed-based threshold is tiny.
        closer_jump_threshold = max(cluster_speed_ms * CAMERA.closer_jump_time_s, CAMERA.closer_jump_min_m)
        if self.cam_decel and self.last_limit_speed_left_dist > 0 and \
           not rear_camera_hold_active(navi_data) and cam_limit_speed_left_dist < (self.last_limit_speed_left_dist - closer_jump_threshold):
          self._log_reset(f"decel reset (dist jumped closer): cam_type={cam_type} {self.last_limit_speed_left_dist:.0f}m -> {cam_limit_speed_left_dist:.0f}m")
          self.cam_decel = False

        elif (self.cam_decel and cam_limit_speed_left_dist >
              self.last_limit_speed_left_dist + max(cluster_speed_ms * CAMERA.farther_jump_time_s, CAMERA.farther_jump_min_m)):
          self._log_reset(
            f"decel reset (new distinct event, dist jumped farther): cam_type={cam_type} " +
            f"{self.last_limit_speed_left_dist:.0f}m -> {cam_limit_speed_left_dist:.0f}m"
          )
          self.cam_decel = False

        if self.cam_decel and self.last_road_name and current_road_name and current_road_name != self.last_road_name:
          self._log_reset(f"decel reset (road changed): cam_type={cam_type} {self.last_road_name} -> {current_road_name}")
          self.cam_decel = False

        if tight_zone and not (min_limit <= cam_limit_speed <= max_limit and (self.cam_decel or cam_limit_speed_left_dist < starting_dist)):
          self._log_throttled(
            "gate_rejected",
            "bump/school gate REJECTED: cam_limit_speed=%s (min=%s,max=%s), dist=%s, starting_dist=%.1f, decel=%s",
            cam_limit_speed, min_limit, max_limit, cam_limit_speed_left_dist, starting_dist, self.cam_decel,
          )

        self.last_limit_speed_left_dist = cam_limit_speed_left_dist
        self.last_road_name = current_road_name

        if min_limit <= cam_limit_speed <= max_limit and (self.cam_decel or cam_limit_speed_left_dist < starting_dist):
          is_limit_zone = not self.cam_decel

          if not self.cam_decel:
            self.started_dist = cam_limit_speed_left_dist
            self.started_speed = cluster_speed_clu
            self.cam_decel = True

          diff_speed = self.started_speed - (cam_limit_speed * cam_speed_factor)

          total_decel_dist = self.started_dist - safe_dist
          remain_decel_dist = cam_limit_speed_left_dist - safe_dist

          decel_rate_factor = 0
          if remain_decel_dist > 0. and total_decel_dist > 0. and diff_speed > 0. and \
             (section_left_dist is None or section_left_dist < SECTION.end_distance_m or cam_type in CAMERA.section_start_types):
            decel_rate_factor = (remain_decel_dist / total_decel_dist) ** CAMERA.decel_exponent

          target_speed = cam_limit_speed * cam_speed_factor + int(decel_rate_factor * diff_speed)

          self._log_throttled(
            "target_speed",
            "cam_type=%s target_speed=%.1f, is_limit_zone=%s, dist=%s, starting_dist=%.1f",
            cam_type, target_speed, is_limit_zone, cam_limit_speed_left_dist, starting_dist,
            force=is_limit_zone,
          )

          return target_speed, is_limit_zone

      self.last_road_name = current_road_name

      if section_left_dist is not None and section_limit_speed is not None and section_left_dist > 0:
        if min_limit <= section_limit_speed <= max_limit:
          self._reset_camera_decel()

          is_limit_zone = not self.sec_decel
          if not self.sec_decel:
            self.sec_decel = True

          speed_diff = 0
          if section_adjust_speed is not None and section_adjust_speed:
            speed_diff = (section_limit_speed - section_avg_speed) * SECTION.speed_error_gain
            speed_diff *= min(max((section_left_dist - SECTION.adjustment_start_distance_m) * SECTION.adjustment_gain_per_m, 0.), 1.)

          target_speed = section_limit_speed * cam_speed_factor + speed_diff

          return target_speed, is_limit_zone

    except Exception as error:
      # A navigation failure must release the current speed limit for the controls loop.
      log.exception("Error calculating max speed", exc_info=error)

    self._reset_decel_states()
    return default_return_value

  def get_camera_limit_speed_stock(self, car_state, cluster_speed_clu):
    navi_speed_kph = float(getattr(car_state, 'naviSpeed', 0.) or 0.)
    speed_limit = self.conv.kph_to_clu(navi_speed_kph) \
      if getattr(car_state, 'naviActive', False) and navi_speed_kph > 0 else car_state.speedLimit
    speed_limit_distance = car_state.speedLimitDistance
    cluster_speed_ms = self.conv.clu_to_ms(cluster_speed_clu)
    speed_limit_ms = self.conv.clu_to_ms(speed_limit)

    if speed_limit_distance <= 0 or speed_limit <= 0:
      self.stock_decel = False
      return 0, False

    safe_dist = cluster_speed_ms * STOCK_CAMERA.safe_time_s
    decel_dist = speed_limit_distance - safe_dist

    is_limit_zone = not self.stock_decel
    if decel_dist > 0:
      if not self.stock_decel:
        self.stock_decel = True

    # v_i^2 = v_f^2 + 2ad (physics formula)
    temp = speed_limit_ms**2 + 2 * STOCK_CAMERA.decel_mps2 * decel_dist

    if temp < 0:
      speed_ms = speed_limit_ms
    else:
      speed_ms = math.sqrt(temp)

    calculated_speed = self.conv.ms_to_clu(speed_ms)
    target_speed = max(speed_limit, min(STOCK_CAMERA.max_target_speed_clu, calculated_speed))

    return target_speed, is_limit_zone

def signal_handler(_sig, _frame):
  log.info('Ctrl+C pressed, exiting.')
  terminate_flag.set()
  sys.exit(0)

if __name__ == "__main__":
  signal.signal(signal.SIGINT, signal_handler)
  main()
