#!/usr/bin/env python3
"""Start the cluster and load only the selected USB or HDMI display backend."""

import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True, slots=True)
class BootstrapConfig:
  base_dir: Path = Path(__file__).resolve().parents[4]
  thread_env: tuple[str, ...] = ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS", "NUMEXPR_NUM_THREADS")
  min_nice: int = 5
  cpu_cores: tuple[int, ...] = (0, 1, 2)


BOOTSTRAP = BootstrapConfig()
if str(BOOTSTRAP.base_dir) not in sys.path:
  sys.path.insert(0, str(BOOTSTRAP.base_dir))


def configure_cluster_runtime() -> None:
  # Limit this auxiliary process before imports initialize native worker pools.
  for name in BOOTSTRAP.thread_env:
    os.environ[name] = "1"
  if sys.platform == "linux" and "numpy" in sys.modules and os.environ.get("CLUSTER_NATIVE_BOOTSTRAP") != "1":
    # manager forks after importing NumPy. Replace only its cluster child, with
    # the same PID, so inherited native pools see the limits before loading.
    from openpilot.common.logging_extra import json_robust_dumps
    from openpilot.common.swaglog import cloudlog

    environment = dict(os.environ, CLUSTER_NATIVE_BOOTSTRAP="1",
                       CLUSTER_LOG_CONTEXT=json_robust_dumps(cloudlog.get_ctx()))
    os.execve(sys.executable, [sys.executable, str(Path(__file__).resolve())], environment)
  serialized_context = os.environ.pop("CLUSTER_LOG_CONTEXT", None)
  # swaglog -> logging_extra already imports NumPy, so even these common
  # modules must wait until after the process-local environment is prepared.
  from openpilot.common.realtime import drop_realtime
  from openpilot.common.swaglog import cloudlog

  if serialized_context is not None:
    try:
      context = json.loads(serialized_context)
      if not isinstance(context, dict):
        raise ValueError("Log context must be an object")
      cloudlog.bind_global(**context)
    except (TypeError, ValueError):
      cloudlog.warning("Cannot restore cluster log context: invalid metadata")
  if sys.platform == "linux":
    try:
      drop_realtime()
      current = os.getpriority(os.PRIO_PROCESS, 0)
      os.setpriority(os.PRIO_PROCESS, 0, max(current, BOOTSTRAP.min_nice))
    except OSError as e:
      cloudlog.warning(f"Failed to lower cluster scheduling priority: {e}")


def run_cluster(config) -> None:
  from openpilot.selfdrive.addon.cluster.cluster_config import NETWORK, USB
  from openpilot.selfdrive.addon.cluster.cluster_logging import flog
  from openpilot.selfdrive.addon.cluster.cluster_policy import enforce_cluster_transport

  transport = config.display_transport
  flog(f"[CLUSTER_START] transport={transport} codec=h264")
  if not enforce_cluster_transport(config.params, transport):
    flog("[CLUSTER_EXIT] Selected transport is blocked by the cluster policy.")
    return

  from openpilot.selfdrive.addon.cluster.dependencies import ensure_cluster_dependencies
  if not ensure_cluster_dependencies(config):
    flog("[CLUSTER_EXIT] Cluster selection changed while preparing dependencies.")
    return

  if transport == USB.name:
    # Dependency probes can take long enough for the eGPU to appear.
    if not enforce_cluster_transport(config.params, transport):
      flog("[CLUSTER_EXIT] USB transport became unavailable during dependency preparation.")
      return
    from openpilot.selfdrive.addon.cluster.usb_display.main import run_usb_cluster
    run_usb_cluster(config)
  elif transport == NETWORK.name:
    from openpilot.selfdrive.addon.cluster.hdmi_display.main import run_network_cluster
    run_network_cluster(config)
  else:
    raise ValueError(f"Unsupported cluster display transport: {transport}")


def main() -> None:
  # Keep startup diagnostics available before imports that load native libraries.
  from openpilot.selfdrive.addon.cluster.cluster_logging import (
    close_log,
    initialize_crash_log,
    initialize_log,
    record_crash,
    record_shutdown_stage,
  )

  initialize_crash_log()
  cloudlog = None
  stage = "runtime bootstrap"
  try:
    configure_cluster_runtime()
    stage = "core imports"
    from setproctitle import setproctitle

    from openpilot.common.realtime import set_core_affinity
    from openpilot.common.swaglog import cloudlog

    setproctitle("openpilot.selfdrive.addon.cluster.cluster_run")
    cloudlog.bind(daemon="cluster")
    set_core_affinity(list(BOOTSTRAP.cpu_cores))

    cloudlog.info("Starting cluster display process...")
    stage = "cluster imports"
    from openpilot.selfdrive.addon.cluster.cluster_config import ClusterConfig

    stage = "cluster startup or main loop"
    initialize_log(camera_logger=cloudlog.info)
    run_cluster(ClusterConfig())
  except KeyboardInterrupt:
    if cloudlog is not None:
      cloudlog.info("Cluster process interrupted by user.")
  except Exception as error:
    record_crash(error, stage)
    if cloudlog is not None:
      cloudlog.exception("Cluster crashed")
    raise
  finally:
    record_shutdown_stage("launcher_finalize_begin")
    close_log()
    record_shutdown_stage("launcher_finalize_end")
    # Native workers and interpreter finalizers can still abort after main
    # returns. Keep faulthandler and its descriptor alive for that teardown;
    # exec or process exit releases the non-inheritable descriptor.


if __name__ == "__main__":
  main()
