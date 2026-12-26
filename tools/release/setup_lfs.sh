#!/usr/bin/env bash

if [ -n "$INCLUDE_BIG_MODEL" ]; then
  python3 -m openpilot.selfdrive.modeld.prepare_nav_model --verify
  cat > .gitattributes <<'EOF'
openpilot/selfdrive/modeld/models/big_*_tinygrad.safetensors filter=lfs diff=lfs merge=lfs -text
openpilot/selfdrive/modeld/models/big_nav_driving_supercombo.onnx filter=lfs diff=lfs merge=lfs -text
EOF
fi

# Reset filters and hooks for the release checkout.
git config --local core.hooksPath "$(git rev-parse --git-common-dir)/hooks"
./lfs.py install
