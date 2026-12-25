#!/usr/bin/env bash
# One mapping for a full checkout and an already bundled standalone receiver.
package_valid_file() {
  [[ "$1" =~ ^([a-zA-Z0-9_]+\.py|README\.md|requirements\.txt|receiver_assets\.txt|cluster-(hdmi|navdy)\.service|scripts/[a-zA-Z0-9_-]+\.sh|assets/fonts/[a-zA-Z0-9_-]+\.ttf|assets/(icons|icons_mici/longitudinal)/[a-zA-Z0-9_-]+\.png|assets/navigation/direction_[a-z_]+\.png|assets/nav_sdi/(roadLlimit_speed|school_zone|speed_(bump|camera(_limit)?|signal_camera)|[a-z][a-z0-9]*(_[a-z0-9]+)*_[1-9][0-9]*)\.png|assets/nav_tbt/(direction_[a-z][a-z0-9]*(_[a-z0-9]+)*|by_type/(1[0-9]{3}|day_2_tbt_guide([1-9][0-9]{0,2}|85_1)_color0))\.png)$ ]]
}
package_safe_parents() {
  local directory=$1 name=$2 parent=$2
  [[ ! -L "$directory/$name" ]] || return 1
  while [[ "$parent" == */* ]]; do
    parent=${parent%/*}
    [[ ! -L "$directory/$parent" ]] || return 1
    [[ ! -e "$directory/$parent" || -d "$directory/$parent" ]] || return 1
  done
}
package_add_file() {
  local name=$1 root=$2 source=${3:-$1}
  package_valid_file "$name" || fail "Unexpected package filename: $name"
  package_safe_parents "$root" "$source" || fail "Unsafe package path: $name"
  [[ -f "$root/$source" ]] || fail "Package is missing $name. Use a full checkout or a complete standalone bundle."
  [[ " ${files[*]} " != *" $name "* ]] || fail "Duplicate package path: $name"
  files+=("$name")
  file_sources+=("$root/$source")
}
package_collect_files() {
  local source relative required shared asset_root
  files=()
  file_sources=()
  [[ ! -L "$PACKAGE_DIR/scripts" && ! -L "$PACKAGE_DIR/assets" ]] || fail 'Package directories must not be symlinks.'
  for relative in README.md requirements.txt receiver_assets.txt cluster-hdmi.service cluster-navdy.service; do
    package_add_file "$relative" "$PACKAGE_DIR"
  done
  for source in "$PACKAGE_DIR"/*.py "$PACKAGE_DIR"/scripts/*.sh; do
    [[ -e "$source" || -L "$source" ]] || continue
    # In-place installations may still contain modules from the old receiver.
    case "${source##*/}" in cluster_protocol.py|frame_stream.py|tcp_diagnostics.py|atc_labels.py) continue;; esac
    package_add_file "${source#"$PACKAGE_DIR/"}" "$PACKAGE_DIR"
  done
  for relative in cluster_renderer.py cluster_render_support.py; do
    if [[ " ${files[*]} " != *" $relative "* ]]; then
      shared=$(cd -- "$PACKAGE_DIR/../.." && pwd -P)
      package_add_file "$relative" "$shared"
    fi
  done
  for relative in model_render_support.py hud_render_support.py color_support.py; do
    if [[ " ${files[*]} " != *" $relative "* ]]; then
      shared=$(cd -- "$PACKAGE_DIR/../../../.." && pwd -P)
      package_add_file "$relative" "$shared"
    fi
  done
  if [[ -d "$PACKAGE_DIR/assets" ]]; then
    asset_root=$PACKAGE_DIR
  else
    shared=$(cd -- "$PACKAGE_DIR/../.." && pwd -P)
    asset_root=$(cd -- "$shared/../.." && pwd -P)
    # Repo assets live under selfdrive/assets; bundle paths start with assets/.
  fi
  while IFS= read -r relative || [[ -n "$relative" ]]; do
    relative=${relative%$'\r'}
    [[ "$relative" == assets/* ]] && package_valid_file "$relative" || fail 'Invalid receiver asset path.'
    package_add_file "$relative" "$asset_root"
  done < "$PACKAGE_DIR/receiver_assets.txt"
  for required in cluster_receiver.py control_socket.py hdmi_display.py hdmi_profiles.py display_controls.py texture_presenter.py touch_status.py \
    receiver_build.py receiver_dependencies.py receiver_resources.py h264_receiver.py h264_protocol.py h264_jitter.py rtp_arrival.py \
    h264_scene.py scene_layers.py camera_frame.py path_worker.py \
    tbt_icons.py \
    cluster_renderer.py cluster_render_support.py model_render_support.py hud_render_support.py color_support.py \
    assets/fonts/NotoSansKR-Bold.ttf scripts/common.sh scripts/package_sources.sh scripts/prepare_h264.sh \
    scripts/update.sh scripts/incremental.sh scripts/ssh_port.sh scripts/ensure_wifi.sh scripts/wifi_boot_setup.sh scripts/wifi_power_save.sh \
    scripts/fan_setup.sh scripts/udp_buffer_setup.sh scripts/navdy_setup.sh navi_tbt_bridge.py navdy_protocol.py navdy_pairing.py navdy_confirmation.py; do
    [[ " ${files[*]} " == *" $required "* ]] || fail "Package is missing $required."
  done
}
