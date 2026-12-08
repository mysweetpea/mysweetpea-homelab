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
  grep -qE ' - nfs4 [^ ]*100\.82\.13\.16:' "/proc/$pid/mountinfo" || continue
  found=1
  if [[ "$mode" == "--check" ]]; then
    echo "Longhorn NFS backup mount present in longhorn-manager PID $pid"
  else
    nsenter "--mount=/proc/$pid/ns/mnt" -- umount -a -t nfs4 -f -l
    echo "detached Longhorn NFS mounts in longhorn-manager PID $pid"
  fi
done
if (( ! found )); then
  echo "no Longhorn NFS backup mount found"
fi