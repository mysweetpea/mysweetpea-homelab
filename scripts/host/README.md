# Host-level node files (k3s-master / worker-a / worker-b)

Verbatim copies from the live nodes, kept here because none of this is managed by
ArgoCD or Helm. `docs/disaster-recovery.md` wires them into the rebuild sequence.

| File | Target | Notes |
|---|---|---|
| `netplan-k3s-master.yaml` | `/etc/netplan/00-installer-config.yaml` on k3s-master | static 192.168.20.40 on ens18 |
| `netplan-k3s-worker-a.yaml` | `/etc/netplan/` on k3s-worker-a | static 192.168.20.43, VLAN 20 on enp1s0f0 |
| `netplan-k3s-worker-b.yaml` | `/etc/netplan/` on k3s-worker-b | static 192.168.20.41, VLAN 20 on enp0s31f6 |
| `registries.yaml` | `/etc/rancher/k3s/registries.yaml` on all nodes | docker.io → mirror.gcr.io |
| `netbird-dnat-fix.sh` + `netbird-dnat-fix.service` + `netbird-dnat-fix.timer` | all 3 nodes: `/usr/local/sbin/` + `/etc/systemd/system/` (requires `iptables-legacy` pkg installed) | `systemctl enable --now netbird-dnat-fix.timer`; self-heals mangle FORWARD every 15s (NetBird rebuilds chains); pins DNAT ACCEPT immediately above NetBird's `ctstate DNAT` DROP while keeping route mark `0x1bd21` (filter FORWARD netpol + `NETBIRD-RT-FWD-IN` + return MASQUERADE stay stock) |
| `netbird-forward-setup.sh` | k3s-master: `/usr/local/bin/`, run once after NetBird connects | iptables ACCEPT/MASQUERADE for wt0 |
| `fix-netbird-metallb.sh` | k3s-master: `/usr/local/sbin/` | earlier variant of the same DNAT fix, kept for reference |
| `guard-lb-ips.sh` | k3s-master: `/root/`, cron `*/10 * * * *` | flushes MetalLB /32s that appear on ens18; reads `/root/.gotify-backup-token` |
| `k3s-audit-policy.yaml` | k3s-master: `/etc/rancher/k3s/audit-policy.yaml` | API-server audit policy — logs mutations, secret/RBAC reads, exec/attach bodies; logs to `/var/lib/rancher/k3s/audit.log` (50 MB x 3, 7 days) |

Also on k3s-master: `/etc/rancher/k3s/config.yaml` — `disable: [servicelb]` plus the five audit `kube-apiserver-arg` entries (`audit-log-path`, `audit-log-maxage=7`, `audit-log-maxsize=50`, `audit-log-maxbackup=3`, `audit-policy-file=/etc/rancher/k3s/audit-policy.yaml`). Workers join with `K3S_URL=https://192.168.20.40:6443` + the server token.

The AppArmor profile (`scripts/apparmor/`) and the Longhorn NFS shutdown guard
(`scripts/longhorn/`) have their own install scripts and are required on every node too.
