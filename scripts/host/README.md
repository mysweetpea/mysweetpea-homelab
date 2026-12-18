# Host-level node files (k3s-master / worker-a / worker-b)

Verbatim copies from the live nodes, kept here because none of this is managed by
ArgoCD or Helm. `docs/disaster-recovery.md` wires them into the rebuild sequence.

| File | Target | Notes |
|---|---|---|
| `netplan-k3s-master.yaml` | `/etc/netplan/00-installer-config.yaml` on k3s-master | static 192.168.20.40 on ens18 |
| `netplan-k3s-worker-a.yaml` | `/etc/netplan/` on k3s-worker-a | static 192.168.20.43, VLAN 20 on enp1s0f0 |
| `netplan-k3s-worker-b.yaml` | `/etc/netplan/` on k3s-worker-b | static 192.168.20.41, VLAN 20 on enp0s31f6 |
| `registries.yaml` | `/etc/rancher/k3s/registries.yaml` on all nodes | docker.io → mirror.gcr.io |
| `netbird-dnat-fix.sh` + `netbird-dnat-fix.service` | k3s-master: `/usr/local/sbin/` + `/etc/systemd/system/` | `systemctl enable --now netbird-dnat-fix`; kube-proxy mark vs NetBird DNAT guard |
| `netbird-forward-setup.sh` | k3s-master: `/usr/local/bin/`, run once after NetBird connects | iptables ACCEPT/MASQUERADE for wt0 |
| `fix-netbird-metallb.sh` | k3s-master: `/usr/local/sbin/` | earlier variant of the same DNAT fix, kept for reference |
| `guard-lb-ips.sh` | k3s-master: `/root/`, cron `*/10 * * * *` | flushes MetalLB /32s that appear on ens18; reads `/root/.gotify-backup-token` |

Also on k3s-master (2 lines, easy to recreate — `disable: [servicelb]`):
`/etc/rancher/k3s/config.yaml`. Workers join with `K3S_URL=https://192.168.20.40:6443` + the server token.

The AppArmor profile (`scripts/apparmor/`) and the Longhorn NFS shutdown guard
(`scripts/longhorn/`) have their own install scripts and are required on every node too.
