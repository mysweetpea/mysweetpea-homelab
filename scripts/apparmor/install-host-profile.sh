#!/usr/bin/env bash
# Install and immediately load the persistent host AppArmor profile.
# Usage: install-host-profile.sh /path/to/cri-containerd.apparmor.d
set -euo pipefail

SRC="${1:-}"
DST=/etc/apparmor.d/cri-containerd.apparmor.d
[[ $EUID == 0 ]] || { echo "run as root"; exit 1; }
[[ -n "$SRC" && -f "$SRC" ]] || { echo "usage: $0 /path/to/cri-containerd.apparmor.d"; exit 1; }

if [[ -f "$DST" ]]; then
  cp -a "$DST" "$DST.pre-$(date +%Y%m%d-%H%M%S)"
fi
install -m 0644 "$SRC" "$DST"
# Replacing the named profile updates it for existing processes too. Do not
# restart k3s: containerd will see the persistent profile and skip its own load.
apparmor_parser -r "$DST"
aa-status 2>/dev/null | grep -q 'cri-containerd.apparmor.d' || {
  echo "profile did not load"; exit 1;
}
echo "APPARMOR_PROFILE_LOADED $DST"