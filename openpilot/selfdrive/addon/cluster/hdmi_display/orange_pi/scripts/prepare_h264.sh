#!/usr/bin/env bash
# Prepare the pinned media stack while the current HDMI service is still running.
set -euo pipefail
source "$(dirname -- "${BASH_SOURCE[0]}")/common.sh"
require_pi_python
[[ $# == 0 || ( $# == 1 && $1 == --check ) ]] || fail 'Usage: prepare_h264.sh [--check]'
export PYGAME_HIDE_SUPPORT_PROMPT=1 OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1
probe="$PACKAGE_DIR/receiver_dependencies.py"
ready() {
  "$PI_PYTHON" -I -B "$probe" check </dev/null
}
if ready; then
  exit 0
fi
if [[ $# != 0 ]]; then exit 1; fi

# Keep the KMSDRM-enabled SDL package and the system interpreter intact.
if ! "$PI_PYTHON" -I -B "$probe" system </dev/null; then
  timeout -k 5 90 apt-get update || true
  timeout -k 5 150 apt-get install -y --no-install-recommends python3-pip python3-pygame || true
fi
if ! timeout -k 5 360 "$PI_PYTHON" -I -B "$probe" install </dev/null || ! ready; then
  fail 'Required H.264 dependencies are unavailable; receiver replacement cancelled.'
fi
