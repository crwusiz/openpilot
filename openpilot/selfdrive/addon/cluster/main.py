"""Select a display backend after the common cluster process bootstrap."""

from openpilot.common.swaglog import cloudlog
from openpilot.selfdrive.addon.cluster.cluster_config import NETWORK, USB, ClusterConfig
from openpilot.selfdrive.addon.cluster.cluster_logging import close_log, flog, initialize_log
from openpilot.selfdrive.addon.cluster.cluster_policy import enforce_cluster_transport


def cluster_main():
  initialize_log(camera_logger=cloudlog.info)
  try:
    cloudlog.info("Initializing Cluster Config...")
    config = ClusterConfig()
    flog(f"[CLUSTER_START] transport={config.display_transport} codec=h264")
    if not enforce_cluster_transport(config.params, config.display_transport):
      flog("[CLUSTER_EXIT] Selected transport is blocked by the cluster policy.")
      return
    from openpilot.selfdrive.addon.cluster.dependencies import ensure_cluster_dependencies
    if not ensure_cluster_dependencies(config):
      flog("[CLUSTER_EXIT] Cluster selection changed while preparing dependencies.")
      return

    # Dependency probes can take long enough for the eGPU to appear.
    if config.display_transport == USB.name:
      if not enforce_cluster_transport(config.params, config.display_transport):
        flog("[CLUSTER_EXIT] USB transport became unavailable during dependency preparation.")
        return
      from openpilot.selfdrive.addon.cluster.usb_display.main import run_usb_cluster
      run_usb_cluster(config)
    elif config.display_transport == NETWORK.name:
      from openpilot.selfdrive.addon.cluster.hdmi_display.main import run_network_cluster
      run_network_cluster(config)
    else:
      raise ValueError(f"Unsupported cluster display transport: {config.display_transport}")
  finally:
    close_log()
