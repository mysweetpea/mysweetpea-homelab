# Syncthing hub

Always-on sync peer for personal devices (and later, per-person family folders).
Replaced Resilio Sync (Oct 2026).

## Deployment

- Image `ghcr.io/syncthing/syncthing:2.1.7`, namespace `private`, `Recreate` (RWO).
- Config 5Gi on `longhorn` (2 replicas — holds the device identity; losing it means re-pairing every device).
- Data 100Gi on `longhorn-single` (1 replica — every file also exists on a device; Longhorn is thin).
- Sync port `192.168.20.217:22000` TCP+UDP via MetalLB. GUI is **not** published — use
  `kubectl -n private port-forward svc/syncthing-gui 8840:8384` (8888 is taken by gluetun, and the
  PC's own daemon owns 127.0.0.1:8384, so kubectl silently falls back to [::1] if you reuse 8384).
- NetworkPolicies: `allow-syncthing-egress` (22000 tcp+udp, relay 22067, discovery 443 via the shared
  internet policy) and `allow-syncthing-mesh-ingress` (`100.64.0.0/10` — NetBird CGNAT is not covered
  by the shared LAN/VPN policy).
- Hub settings baked in: device name `MySweetPea Hub`, default folder path `/var/syncthing/data`,
  default versioning `staggered` (maxAge 30 days), `ignorePerms` on, `minDiskFree` 5 GB,
  usage reporting declined (`urAccepted=-1`).

## Identity

| | |
|---|---|
| Device ID | `2CJ75UB-3QWPMCW-U3QJXYX-5SQ6Z23-OJOCMWQ-H4MTYIX-RSVT6CI-3ZDA6QB` |
| Sync address (LAN) | `tcp://192.168.20.217:22000` |
| Sync address (NetBird mesh) | `tcp://10.42.0.119:22000` (pod IP — changes if the pod is rescheduled) |
| Kuma monitor | id 70, TCP port check on `192.168.20.217:22000`, Gotify bound |

Clients use both addresses, comma separated, so at home they take the LAN path and off-LAN they ride
the mesh; if neither works Syncthing falls back to the public relay.

## Folders

| Folder ID | Label | Content (2026-12-15) | Hub path | Hub type |
|---|---|---|---|---|
| `mnbx3-n7tay` | laptop | 7 kept files (see incident) | `/var/syncthing/data/laptop` | `receiveonly` |
| `tgcdm-utqpw` | iphone | 1 file (see incident) | `/var/syncthing/data/iphone` | `receiveonly` |

Members: PC (`K6SVQSK`), Laptop (`M5J6DJZ`), iPhone/Synctrain (`JJC5I2Q`), Hub.

**Hub folders are `receiveonly` on purpose.** The hub is a mirror, never a source: with
`sendreceive` a rescan on an empty data volume announced ~9k deletions to every peer (2026-12-11).
Receive-only means local changes on the hub are ignored instead of propagated, and files missing
from the hub are re-fetched from the peers.

Ignore patterns (every device, every folder — per-folder `.stignore` is the only defence):

```
Thumbs.db
desktop.ini
.DS_Store
._*
~$*
*.tmp
$RECYCLE.BIN
.sync
```

## Ops notes

- **Purging junk without 30 days of `.stversions` bloat:** pause the folder, set `versioning type ""`,
  `rm -rf` the junk, rescan, set `staggered` back, unpause.
- **Backups:** the config volume carries `recurring-job-group.longhorn.io/default=enabled` (nightly
  snapshot + offsite backup). The data volume is now **enabled** too (3 backups, ~2.4 GB each — it
  only holds live data; trim is dead so blocks linger). Nightly restic on the PC also covers
  `/mnt/software/personal/sync` (tag `sync-YYYYMMDD`, 04:00 timer).
- **NetBird routing trap:** Linux NetBird clients install a route for `192.168.20.0/24` that reaches
  node IPs but *not* MetalLB VIPs, which silently pushes Syncthing onto the public relay. On
  LAN-resident machines run `netbird networks deselect "MetalLB / node LAN" "private"` and restart
  Syncthing.
- **Family:** handled by Nextcloud, not this hub (decided Oct 2026 — Syncthing has no accounts,
  quotas or per-user isolation, which is too much machinery for non-technical relatives).
  This hub is personal-only: owner's PC, laptop and phone.

## Incident 2026-12-11 (mass delete) and the guards now in place

**What happened:** the hub's config volume was restored from a Longhorn backup (device identity +
folder indexes saying 7,476 iphone / 1,457 laptop files) while its data volume came back empty.
Creating `.stfolder` markers and rescanning made the hub see every indexed file as deleted and
announce 8,953 deletions; the PC applied them at 12:10:24 and the laptop minutes later.
Recovery got 675 docs + 33 exact-name files back out of ext4 free space; the laptop and (later)
the iPhone's Synctrain sandbox (wiped by an app update) turned out to have no copy left.

**Rules that must never be broken:**

1. **Never rescan a hub whose data volume is empty while its index claims files.** If the data is
   gone, wipe the index (`index-v2/folder.*.db`) instead of creating markers.
2. **Never restore/rebind the config volume without the matching data.** The config PVC carries
   `volumeName: pvc-syncthingconfig-restored` in git for exactly this reason.
3. Hub folders stay **`receiveonly`** — the hub must never be able to originate a delete.
4. Deleting files on the hub to clean space: pause, disable versioning, delete, rescan, restore
   versioning (see above).

**Guards now active:** hub `receiveonly`; hub staggered 30 d versioning; PC both folders trash-can
30 d versioning; nightly restic of `/mnt/software/personal/sync`; Longhorn daily backup of the
config and data volumes; config PVC pinned to its restored PV in git.
