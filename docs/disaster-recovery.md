# Disaster recovery — rebuild the homelab from zero

This is the runbook for **this** cluster (k3s-master + worker-a + worker-b + the Oracle
VPS). It is not the installer (`installer/` is the productised fresh-install flow and
does not describe this deployment).

Trigger: the nodes are gone (dead hardware, wiped disks, or a Proxmox host rebuild).
Goal: new nodes that carry on where the old ones left off — same hostnames, same data,
same public URLs.

Read §0–§1 first. They tell you where everything is and which secrets you must have
before you start.

---

## 0. What survives what

| Layer | Where | Notes |
|---|---|---|
| All app definitions (52 apps, values, netpols, ingress routes) | GitHub `mysweetpea/mysweetpea-homelab` | public repo, `main` only |
| Sealed secrets (all app secrets) | `sealed-secrets/` in the repo + app dirs | needs the controller key below |
| Sealed-secrets controller keys (5 keys, incl. active) | restic stage `sealed-secrets/sealed-secrets-key.yaml` | also inside `state.db.gz` |
| Full k8s object store (every object incl. Secrets + CRs) | restic stage `k3s/state.db.gz` | last-resort recovery for anything not in git |
| PostgreSQL logical dumps (affine, authentik, immich, mas, n8n, nextcloud, postgres, subscribers, synapse) | restic stage `pg-dumps/` | daily 02:00, 7 days |
| App data tars (nextcloud, immich, jellyfin config, open-webui, vaultwarden, kuma, grafana, prowlarr, gotify, affine, matrix, netdata alarms) | restic stage | daily 02:30 |
| VPS app state (`/opt/aiostreams`, `/opt/moonbase-lite`, `/opt/llm-proxy` + LiteLLM DB dump) | restic stage | daily 02:30 |
| VPS config extras (`/etc/nginx`, `/var/www/aiostreams` incl. member avatars, `/opt/vps-update`, `/etc/exports`, `/root/.*` state) | restic stage `vps-extras.tar.gz` | daily 02:30 (added 2026-12-18) |
| Longhorn block backups (31 volumes) | VPS NFS `nfs://100.82.13.16:/export/longhorn-backups/cluster` | 3 daily kept ~04:00 |
| DNS, CF tunnel, dashboard/site Workers, KV, NetBird control plane | Cloudflare + app.netbird.io | external, survive |

Three volumes are deliberately unbacked: `syncthing-data` (copies live on PC / laptop /
iPhone), `jellyfin-cache-lh`, `netdata-parent-database` (caches).

---

## 1. Backup stores, passphrases, access

| Store | Address | Passphrase |
|---|---|---|
| restic #1 (offsite) | `sftp:ubuntu@129.213.11.104:/home/ubuntu/restic-repo` | `/root/.restic-passphrase` on k3s-master + Vaultwarden entry |
| restic #2 (desktop pull) | `/mnt/software/homelab backup/restic-repo` on the PC (+ `…/stage` rsync) | `/mnt/software/homelab backup/pass` on the PC + Vaultwarden entry |
| Longhorn backups | VPS NFS export above (NetBird only) | none (NFS export restricted by IP) |

⚠️ The two passphrases are **different** (both saved in Vaultwarden 2026-12-18) — use the
right entry for the right repo. Vaultwarden runs in this cluster and is restored from
these very backups, so in a full outage reading the entry needs the Bitwarden app's
offline-cached vault (phone) — keep the phone vault synced, or one copy on paper.
If the master is gone but the PC is alive, the PC repo has the same stage content
(sealed key, state.db, pg dumps, tars) and its own passphrase.
If the VPS is alive, the offsite repo does too.

Access you need from the PC:

- `git` + GitHub push (repo is public; image-updater push key is a sealed secret).
- Cloudflare account (DNS, tunnel config, dashboard Worker).
- NetBird account (`app.netbird.io`) — setup keys, network routes.
- VPS: `ssh -i ~/.ssh/vps.key ubuntu@129.213.11.104` (passwordless sudo).
- kubectl on k3s-master uses `/etc/rancher/k3s/k3s.yaml`; kubeseal is at
  `/usr/local/bin/kubeseal` on the master.

---

## 2. Node inventory (names are part of the config)

Hostnames must be recreated **exactly** — MetalLB's L2Advertisement selects
`kubernetes.io/hostname: k3s-master`, and 12 workloads are pinned by hostname
(argocd-repo-server, authentik outposts, matrix-synapse, livekit, immich-*, jellyfin,
homepage, scrapling-loader).

| Hostname | IP | Hardware (2026-12) | Disk |
|---|---|---|---|
| `k3s-master` | 192.168.20.40 (ens18) | Proxmox VM 400 on the OptiPlex host (192.168.20.12): 8 vCPU, 16 GB | 120G root + 1950G raw on the OptiPlex HDD (Longhorn data) |
| `k3s-worker-a` | 192.168.20.43 (VLAN 20 on enp1s0f0) | HP EliteBook 745 G5, Ryzen 7 PRO 2700U, 8c, 10 GB | 233G NVMe |
| `k3s-worker-b` | 192.168.20.41 (VLAN 20 on enp0s31f6) | HP EliteBook 840 G6, i5-8365U, 8c, 22 GB | 468G NVMe |

Netplan files: `scripts/host/netplan-k3s-*.yaml` (adjust the MAC match if new NICs).
k3s: `v1.36.7+k3s1`, `/etc/rancher/k3s/config.yaml` on the server is
`disable: [servicelb]` (no other flags), workers join with
`K3S_URL=https://192.168.20.40:6443` + the server token.

---

## 3. Rebuild the nodes

### 3.1 OS + network

Ubuntu 26.04 on all three. For each: set hostname, copy its netplan file to
`/etc/netplan/00-installer-config.yaml`, `sudo netplan apply` (or reboot), confirm the IP.

### 3.2 k3s

On k3s-master:

```bash
sudo mkdir -p /etc/rancher/k3s
printf 'disable:\n  - servicelb\n' | sudo tee /etc/rancher/k3s/config.yaml
sudo cp scripts/host/registries.yaml /etc/rancher/k3s/registries.yaml
curl -sfL https://get.k3s.io | INSTALL_K3S_VERSION=v1.36.7+k3s1 sh -
```

On worker-a and worker-b (token from `sudo cat /var/lib/rancher/k3s/server/node-token` on the master):

```bash
sudo mkdir -p /etc/rancher/k3s
sudo cp scripts/host/registries.yaml /etc/rancher/k3s/registries.yaml
curl -sfL https://get.k3s.io | K3S_URL=https://192.168.20.40:6443 K3S_TOKEN=<token> INSTALL_K3S_VERSION=v1.36.7+k3s1 sh -
```

### 3.3 On every node

```bash
# AppArmor host profile — REQUIRED on kernel 7.x (containerd signal/stacked-peer fix;
# without it PostgreSQL pods die with signal failures)
sudo bash scripts/apparmor/install-host-profile.sh scripts/apparmor/cri-containerd.apparmor.d

# Longhorn NFS shutdown guard
sudo bash scripts/longhorn/install-nfs-shutdown-guard.sh

# NetBird (needed for the VPS → MetalLB relay and the Longhorn NFS backup target)
curl -fsSL https://pkgs.netbird.io/install.sh | sh
sudo netbird up --setup-key <SETUP-KEY from app.netbird.io>
```

### 3.4 On k3s-master only (host extras)

```bash
sudo install -m755 scripts/host/netbird-dnat-fix.sh /usr/local/sbin/
sudo install -m644 scripts/host/netbird-dnat-fix.service scripts/host/netbird-dnat-fix.timer /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now netbird-dnat-fix.timer
# repeat on worker-a and worker-b (install `iptables` apt package on workers first so iptables-legacy exists)
sudo install -m755 scripts/host/guard-lb-ips.sh /root/       # cron: */10 * * * *
```

Do NOT run the retired `netbird-forward-setup.sh` (it bypassed kube-router NetworkPolicy with a
FORWARD-1 ACCEPT; NetBird + `netbird-dnat-fix.timer` already handle routed traffic cleanly).
Do NOT create a legacy `netbird-lan-route.service` on VPS nodes (NetBird manages routes itself in
`table netbird`; the old main-table unit failed on every boot). `netbird-dnat-fix.timer` is REQUIRED
so VPS→Traefik (192.168.20.210) traffic survives NetBird route-peer failover to `k3s-master` — without
it, master hits NetBird's mangle DNAT DROP and `media.mysweetpea.cc` blackholes for hours (Dec 31 outage).

cron on master: `*/10 * * * * /root/guard-lb-ips.sh`, plus the backup scripts:
copy `scripts/backup/*.sh` to `/root/backup-scripts/`, set
`VPS_REPO=sftp:ubuntu@129.213.11.104:/home/ubuntu/restic-repo`,
`VPS_SSH=ubuntu@100.82.13.16` and `KUMA_PUSH_TOKEN` (monitor 56 push token, visible in
the Kuma UI after restore), write `/root/.restic-passphrase` from the offline copy,
create a Gotify app token for `/root/.gotify-backup-token`, then run
`sudo bash scripts/backup/setup-cron.sh`.

---

## 4. NetBird: new peers need wiring on the VPS

Rebuilt nodes enroll as NEW peers with NEW 100.82.x IPs. Until these are fixed the
Longhorn backup target and the VPS→cluster relay are dead:

1. In app.netbird.io: approve/enable the network route for `192.168.20.0/24` pointing at
   the **new master** peer (the old peer is gone).
2. On the VPS, replace the three old peer IPs in `/etc/exports` with the new ones:
   `100.82.213.0` (was worker-a), `100.82.92.245` (was worker-b), `100.82.169.28` (was master),
   then `sudo exportfs -ra`.
3. Probe from the VPS: `curl -m5 http://192.168.20.210/ping` should reach the new Traefik
   (after §5), and `sudo mount -t nfs4 100.82.13.16:/export/longhorn-backups/cluster /mnt` from
   a node should list backups.

---

## 5. Core components (on k3s-master, before ArgoCD)

Order matters: helm cores → sealed-secrets controller + key → ArgoCD + root app → sealed
secret CRs → Longhorn settings.

### 5.1 Helm cores

```bash
export KUBECONFIG=/etc/rancher/k3s/k3s.yaml
helm repo add argo https://argoproj.github.io/argo-helm
helm repo add jetstack https://charts.jetstack.io
helm repo add longhorn https://charts.longhorn.io
helm repo update

helm install cert-manager jetstack/cert-manager -n cert-manager --create-namespace \
  --version v1.22.0 --set crds.enabled=true
helm install longhorn longhorn/longhorn -n longhorn-system --create-namespace \
  --version 1.13.1
```

### 5.2 sealed-secrets controller + key

The controller runs as a plain Deployment (no helm release), image
`docker.io/bitnami/sealed-secrets-controller:0.41.2`:

```bash
kubectl apply -f https://github.com/bitnami-labs/sealed-secrets/releases/download/v0.41.2/controller.yaml
```

Restore the keys from restic (any stage snapshot), then restart the controller:

```bash
export RESTIC_REPOSITORY=sftp:ubuntu@129.213.11.104:/home/ubuntu/restic-repo
export RESTIC_PASSWORD="$(cat /root/.restic-passphrase)"   # from offline copy
restic dump latest /var/backups/restic-stage/sealed-secrets/sealed-secrets-key.yaml \
  | kubectl apply -f -
kubectl -n kube-system rollout restart deploy/sealed-secrets-controller
```

(If the VPS repo is gone, take `sealed-secrets/sealed-secrets-key.yaml` from the PC repo's
`homelab-*` snapshot the same way.)

### 5.3 ArgoCD + the root app

```bash
helm install argocd argo/argo-cd -n argocd --create-namespace \
  --version 10.21.2 -f apps/infra/argocd/values.yaml
kubectl apply -f bootstrap/root-application.yaml
```

`apps/infra/argocd/values.yaml` carries the Argocd custom health checks and resource
limits (never `helm upgrade` without it). argocd-image-updater is an ArgoCD app
(chart 1.5.4), not a manual install.

### 5.4 Traefik + DNS + issuers + Longhorn config

```bash
# k3s bundled Traefik config (HelmChartConfig; k3s picks it up from its manifests dir)
sudo cp apps/infra/traefik-k3s/traefik.yaml apps/infra/traefik-k3s/traefik-config.yaml \
  /var/lib/rancher/k3s/server/manifests/
kubectl apply -f apps/infra/coredns-custom.yaml
kubectl apply -f apps/infra/cert-manager/cluster-issuer.yaml

# Longhorn settings / jobs / backup target (longhorn is helm-managed, these are CRs)
kubectl apply -f apps/infra/longhorn/settings.yaml
kubectl apply -f apps/infra/longhorn/recurring-jobs.yaml
kubectl apply -f apps/infra/longhorn/recurring-job-daily-snapshot.yaml
kubectl apply -f sealed-secrets/longhorn-system/longhorn-basic-auth.yaml
kubectl apply -f apps/infra/longhorn/ui-auth.yaml
kubectl -n longhorn-system patch backuptargets.longhorn.io default --type merge \
  -p '{"spec":{"backupTargetURL":"nfs://100.82.13.16:/export/longhorn-backups/cluster"}}'
```

The `longhorn` and `longhorn-single` StorageClasses come from the repo (the `syncthing`
app owns `longhorn-single`); `longhorn` default class is created by the chart.

### 5.5 Sealed secrets

```bash
kubectl apply -R -f sealed-secrets/
```

Then watch `kubectl get applications -n argocd` until everything is Synced/Healthy.
Apps that reference secrets will CrashLoop until the secrets exist — that is expected;
after this step they converge. The controller decrypts each SealedSecret into its Secret.

---

## 6. Restore data

### 6.1 Longhorn volumes (primary path)

After sync, every PVC exists as a fresh **empty** Longhorn volume, with new
`pvc-<uuid>` volume names that do not match the old ones. Backups are keyed by the OLD
volume name:

```bash
kubectl -n longhorn-system get backups.longhorn.io \
  -o custom-columns=N:.metadata.name,V:.metadata.labels.backup-volume,D:.status.lastSyncedAt | sort -k2
```

Per volume that has data:

1. Pause the app's auto-sync (`Application` → disable auto-sync, or
   `kubectl patch application -n argocd <app> --type merge -p '{"spec":{"syncPolicy":{"automated":null}}}'`)
   and scale its workload to 0.
2. Delete the empty PVC: `kubectl -n <ns> delete pvc <pvc>` (its empty Longhorn volume goes with it).
3. Restore the backup into a new volume (this exact recipe was exercised end-to-end in
   the 2026-12-18 drill — restore + read, bytes matched the live volume):
   ```bash
   B=backup-<id>; kubectl -n longhorn-system get backup.longhorn.io $B -o jsonpath='{.status.url}{"\n"}{.status.volumeSize}{"\n"}'
   kubectl apply -f - <<EOF
   apiVersion: longhorn.io/v1beta2
   kind: Volume
   metadata:
     name: <new-volume-name>
     namespace: longhorn-system
   spec:
     size: "<volumeSize from above>"      # exact byte count, quoted string
     fromBackup: "<url from above>"       # nfs://100.82.13.16:/export/longhorn-backups/cluster?backup=...&volume=...
     numberOfReplicas: 2
     frontend: blockdev
     dataEngine: v1
   EOF
   # wait until state=detached and restoreRequired=false
   kubectl -n longhorn-system get volumes.longhorn.io <new-volume-name> -o jsonpath='{.status.state} {.status.restoreRequired}'
   ```
   (UI alternative: Backup → pick the latest backup → Restore Latest Backup.)
4. Bind a PV + PVC to the restored volume (`volumeHandle` = volume name; the PVC pins
   `volumeName`; tested shape):
   ```yaml
   apiVersion: v1
   kind: PersistentVolume
   metadata: {name: <new-volume-name>-pv}
   spec:
     capacity: {storage: 1Gi}
     volumeMode: Filesystem
     accessModes: [ReadWriteOnce]
     persistentVolumeReclaimPolicy: Retain
     storageClassName: longhorn
     csi:
       driver: driver.longhorn.io
       fsType: ext4
       volumeHandle: <new-volume-name>
   ---
   apiVersion: v1
   kind: PersistentVolumeClaim
   metadata: {name: <pvc-name>, namespace: <ns>}
   spec:
     accessModes: [ReadWriteOnce]
     storageClassName: longhorn
     volumeName: <new-volume-name>-pv
     resources: {requests: {storage: 1Gi}}
   ```
   Mount it in a throwaway pod to read; then delete the test PVC/PV/Volume.
   ⚠️ 2026-12-08 law: a Released PV only rebinds when you clear `spec.claimRef` AND the
   PVC sets `volumeName`.
5. Re-enable sync and scale the app back up. If ArgoCD flags `volumeName` drift (immutable
   field), add `ignoreDifferences` for that PVC in the app's `application.yaml`, or keep
   that one app manual until you pin `volumeName` in git.

Skip restoring the stateless caches: `jellyfin-cache-lh`, `netdata-parent-database`,
`docling-models`, `immich-machine-learning` (re-download), `syncthing-data` (lives on
the devices).

### 6.2 PostgreSQL dumps (fallback / when volumes are not restored)

Dumps load into empty databases; use them when the Longhorn backup is missing, or when
the volume restore is skipped. Restore precedence: **one consistent source per app** —
volume restore OR dump, prefer the volume.

| DB | Instance | User / DB | Password secret |
|---|---|---|---|
| affine, mas, n8n, nextcloud, postgres, subscribers | `postgresql-0` (ns private) | postgres / same name | `postgresql` (`.data.postgres-password`) |
| authentik | `authentik-postgresql-0` (ns dmz) | authentik / authentik | `authentik-postgresql` (`.data.password`) |
| immich | `immich-postgresql-0` (ns private) | immich / immich | `immich-postgresql` (`.data.postgres-password`) |
| synapse | `matrix-synapse-postgresql-0` (ns dmz) | synapse / synapse | `matrix-synapse-db` (`.data.password`) |

```bash
PGPASS=$(kubectl get secret postgresql -n private -o jsonpath='{.data.postgres-password}' | base64 -d)
kubectl exec -i postgresql-0 -n private -- env PGPASSWORD="$PGPASS" psql -U postgres -d affine \
  < <(gzip -dc pg-dumps/affine-YYYYMMDD-020001.sql.gz)
```

(Get the files from `restic dump latest /var/backups/restic-stage/pg-dumps/<file>`.)

### 6.3 Not restored, by design

`syncthing-data` (100G — device copies), `jellyfin-cache-lh`, `netdata-parent-database`,
and anything regenerable (Transcodes, Immich thumbs/encoded-video, model caches).

---

## 7. VPS rebuild (only if the VPS is dead too)

The VPS runs the backup target, the public relay (nginx → Traefik 192.168.20.210 via
NetBird), AIOStreams + filters, moonbase-lite, LiteLLM. Everything needed is in the repo
+ restic stage:

1. New Ubuntu instance; attach/recreate the 150G block volume → mount `/export/longhorn-backups`
   (iSCSI, fstab by UUID); NFS server + `/etc/exports` for the 3 node NetBird IPs
   (see `apps/infra/longhorn/BACKUP-TARGET.md`).
2. NetBird: install + join; note its new 100.82.x IP. If it differs from 100.82.13.16,
   either set it in NetBird or update the backup target URL + runbook references.
3. Packages: nginx, certbot (+plugin), `libnginx-mod-brotli`, NFS, docker.
4. Restore from the restic stage:
   - `aiostreams/config.tar.gz` → `/opt/aiostreams` (compose.yaml, `.env`, sqlite db backup)
   - `moonbase-lite.tar.gz` → `/opt/moonbase-lite` (config.json, data)
   - `llm-proxy-config.tar.gz` + `llm-proxy-db.sql.gz` → `/opt/llm-proxy` + `pg_dumpall` import
   - `vps-extras.tar.gz` → `/etc/nginx`, `/var/www/aiostreams`, `/opt/vps-update`,
     `/etc/exports`, `/root/.*` (warmer/autofill creds, jf keys, moonfin state)
5. Repo: `scripts/vps-aiostreams/` (sidecar filters, units, `nginx-aiostreams-site.conf`,
   `nginx-jellyfin-site.conf`, `jf-ratelimit.conf`, `nginx-main.conf`),
   `scripts/vps-moonbase-lite/` (moonbase_lite.py + unit), `scripts/vps-update/`.
   Install units and the AIOStreams compose project; `docker compose up -d`.
6. Certs: `certbot --nginx` for `aiostreams.mysweetpea.cc`, `moonfin.mysweetpea.cc`,
   `media.mysweetpea.cc` (if the VPS public IP changed, update the grey A records).
7. `vps-update.py` cron (05:30), warmer cron, `aios-autofill.py` cron — as in the repo READMEs.

---

## 8. Verify

- `kubectl get nodes` → 3 Ready; `kubectl get applications -n argocd` → all Synced/Healthy;
  no non-Running pods; no pending LoadBalancer (`kubectl get svc -A --field-selector spec.type=LoadBalancer | grep pending`).
- Sign-in paths: authentik (`auth.mysweetpea.cc`), vault, cloud, photos; Jellyfin play;
  Moonfin sign-in; aiostreams.
- Backups: run `sudo /root/backup-scripts/pg-backup.sh` and `restic-backup.sh` once by hand,
  confirm the snapshot and Kuma monitor 56/75.
- Longhorn: `kubectl -n longhorn-system get backups | tail` shows fresh backups next 04:00.
- Restore drill record (2026-12-18): Longhorn backup `backup-304d0cf5f64d4a9b`
  (igotify-assist-data) → new volume → PV/PVC → pod read = md5 identical to live; pg dump
  `mas-20261217-020001.sql.gz` loaded into a scratch DB = rc 0, 34/34 tables. Resources
  cleaned up afterwards.

---

## 9. Gotchas (all learned the hard way)

- **Sealed-secrets key first.** Applying `sealed-secrets/` before restoring the key
  creates secrets the controller can never decrypt afterwards.
- **Node names are configuration.** New hostnames break MetalLB and pinned workloads.
- **New NetBird peers** need `/etc/exports` + the NetBird route re-pointed (§4).
- **RWO volumes + RollingUpdate = Multi-Attach stall.** Use Recreate (the repo apps already do).
- **Longhorn filesystem-trim is dead on this backend** (iSCSI EOPNOTSUPP) — deleted data
  never returns to the node disk; never trust `df` inside a volume.
- Deleting a Longhorn snapshot triggers a replica coalesce that copies the CHILD snapshot's
  size at HDD speed; don't purge snapshots while the cluster is busy.
- **Never run a restore inside `kubectl exec` without a plan** — the exec timeout kills it
  mid-file (the Nextcloud docroot lesson).
- Rehearse the restore drill every few months: restore one volume into a test PVC and
  load one pg dump into a scratch DB.

---

## Appendix A — measured inventory (2026-12-18)

Helm releases on the cluster (`helm list -A`):

| Release | Namespace | Chart | App |
|---|---|---|---|
| argocd | argocd | argo-cd 10.21.2 | v3.6.7 |
| argocd-image-updater | argocd | argocd-image-updater 1.5.4 | 1.5.1 |
| cert-manager | cert-manager | cert-manager v1.22.0 | v1.22.0 |
| longhorn | longhorn-system | longhorn 1.13.1 | v1.13.1 |
| traefik / traefik-crd | kube-system | k3s bundled 40.1.8 | v3.7.1 |

Everything else is an ArgoCD application (52 of them under the root app) — including
argocd-image-updater, metallb, the ingress routes and network policies.

Longhorn: 34 volumes (33 `pvc-<uuid>` + `syncthing-config-restore`), 31 with daily
backups, 3 excluded (see §0). `longhorn-static` StorageClass exists but is unused.

Manually sealed secrets added by the DR audit (were only in the cluster / state.db):
`dmz/authentik-blueprint-env`, `dmz/matrix-synapse-db`, `dmz/matrix-synapse-oidc`,
`dmz/resend-api`, `private/immich-secrets`, `private/open-webui-integrations`,
`monitoring/update-sentinel-secrets` — all now in `sealed-secrets/`.

Host-level files: `scripts/host/` (netplan ×3, registries.yaml, netbird/iptables scripts).
VPS nginx: `scripts/vps-aiostreams/` (`nginx-aiostreams-site.conf`, `nginx-jellyfin-site.conf`,
`jf-ratelimit.conf`, `nginx-main.conf`, plus the cache snippets and generators).
