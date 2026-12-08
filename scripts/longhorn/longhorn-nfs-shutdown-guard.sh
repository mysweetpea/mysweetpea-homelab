#!/usr/bin/env bash
# Unmount Longhorn's NFS backup target from the longhorn-manager mount
# namespace before containerd/networking stop. This prevents the shutdown
# sync loop from blocking on NFSv4 after the network has gone away.
set -uo pipefail

mode="${1:---check}"
if [[ $EUID -ne 0 ]]; then
  echo "run as root" >&2
  exit 1
fi
case "$mode" in
  --check|--unmount) ;;
  *) echo "usage: $0 [--check|--unmount]" >&2; exit 2 ;;
esac

mapfile -t pids < <(pgrep -f '(^|/)longhorn-manager -d daemon' || true)
found=0
for pid in "${pids[@]:-}"; do
  [[ -n "$pid" && -r "/proc/$pid/mountinfo" ]] || continue
  mountpoints=$(awk '$9 ~ /^nfs/ && $10 ~ /100\.82\.13\.16:/ {print $5}' "/proc/$pid/mountinfo")
  [[ -n "$mountpoints" ]] || continue
  found=1
  if [[ "$mode" == "--check" ]]; then
    echo "Longhorn NFS backup mount present in longhorn-manager PID $pid"
    continue
  fi
  for mountpoint in $mountpoints; do
    python3 - "$pid" "$mountpoint" <<'PY'
import ctypes
import os
import sys

pid = int(sys.argv[1])
mountpoint = sys.argv[2]
rootfd = os.open(f"/proc/{pid}/root", os.O_RDONLY | os.O_DIRECTORY)
mntfd = os.open(f"/proc/{pid}/ns/mnt", os.O_RDONLY)
os.setns(mntfd, os.CLONE_NEWNS)
os.fchdir(rootfd)
os.chroot(".")
os.chdir("/")
libc = ctypes.CDLL(None, use_errno=True)
if libc.umount2(os.fsencode(mountpoint), 2) != 0:  # MNT_DETACH
    error = ctypes.get_errno()
    print(f"umount {mountpoint}: {os.strerror(error)}", file=sys.stderr)
    raise SystemExit(1)
print(f"detached {mountpoint} in longhorn-manager PID {pid}")
PY
  done
done
if (( ! found )); then
  echo "no Longhorn NFS backup mount found"
fi