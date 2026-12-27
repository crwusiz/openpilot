"""Prepare a newly selected cluster mode without installing while onroad."""

import time
from dataclasses import dataclass

from openpilot.selfdrive.addon.cluster.cluster_config import selected_transport
from openpilot.selfdrive.addon.dependencies import (
  DependencyError, DependencyInstallCancelled, activate_groups, groups_for_cluster, groups_ready, prepare_groups,
)
from openpilot.selfdrive.addon.cluster.cluster_logging import flog


@dataclass(frozen=True, slots=True)
class WaitConfig:
  poll_s: float = 1.0
  log_interval_s: float = 30.0
  retry_interval_s: float = 30.0


WAIT = WaitConfig()


def _still_selected(config):
  return config.params.get_bool("ClusterEnable") and selected_transport(config.params) == config.display_transport


def _activate_selected(config, groups):
  if not _still_selected(config):
    return False
  activate_groups(groups)
  return _still_selected(config)


def ensure_cluster_dependencies(config):
  if not _still_selected(config):
    return False
  groups = groups_for_cluster(config.display_transport)
  try:
    if groups_ready(groups):
      return _activate_selected(config, groups)
  except DependencyError as error:
    flog(f"[CLUSTER_DEPS_ERROR] {error}")
    raise

  flog(f"[CLUSTER_DEPS_WAIT] Required groups: {','.join(groups)}; preparation waits for offroad.")
  retry_at = 0.0
  next_wait_log = time.monotonic() + WAIT.log_interval_s
  while _still_selected(config):
    now = time.monotonic()
    if now >= next_wait_log:
      flog(f"[CLUSTER_DEPS_WAIT] Still waiting; offroad={config.params.get_bool('IsOffroad')} groups={','.join(groups)}")
      next_wait_log = now + WAIT.log_interval_s
    if config.params.get_bool("IsOffroad") and now >= retry_at:
      try:
        prepare_groups(groups, cancel_check=lambda: not config.params.get_bool("IsOffroad") or not _still_selected(config))
        if not _activate_selected(config, groups):
          return False
        flog(f"[CLUSTER_DEPS_READY] Prepared groups: {','.join(groups)}")
        return True
      except DependencyInstallCancelled:
        flog("[CLUSTER_DEPS_WAIT] Preparation cancelled because driving state or cluster selection changed.")
      except DependencyError as error:
        flog(f"[CLUSTER_DEPS_ERROR] {error}; retry after {WAIT.retry_interval_s:g} seconds while offroad.")
        retry_at = time.monotonic() + WAIT.retry_interval_s
    time.sleep(WAIT.poll_s)
  return False
