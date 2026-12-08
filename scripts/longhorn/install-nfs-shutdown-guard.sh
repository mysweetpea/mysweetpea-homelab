#!/usr/bin/env bash
# Install the Longhorn NFS shutdown guard on a K3s node.
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
install -m 0755 "$here/longhorn-nfs-shutdown-guard.sh" /usr/local/sbin/longhorn-nfs-shutdown-guard
install -m 0644 "$here/longhorn-nfs-shutdown-guard.service" /etc/systemd/system/longhorn-nfs-shutdown-guard.service
systemctl daemon-reload
systemd-analyze verify /etc/systemd/system/longhorn-nfs-shutdown-guard.service
systemctl enable longhorn-nfs-shutdown-guard.service
systemctl start longhorn-nfs-shutdown-guard.service
/usr/local/sbin/longhorn-nfs-shutdown-guard --check
echo NFS_SHUTDOWN_GUARD_OK