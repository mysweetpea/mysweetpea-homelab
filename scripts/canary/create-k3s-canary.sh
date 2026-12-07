#!/usr/bin/env bash
# Disposable AppArmor/K3s canary on the Proxmox host. Refuses to overwrite a VM.
set -euo pipefail

VMID="${VMID:-404}"
NAME="${NAME:-k3s-canary}"
IP_CIDR="${IP_CIDR:-192.168.20.44/24}"
GATEWAY="${GATEWAY:-192.168.20.1}"
DNS="${DNS:-192.168.20.1}"
IMG="${IMG:-/var/lib/vz/template/cloud/resolute-server-cloudimg-amd64.img}"
PUBKEY_FILE="${PUBKEY_FILE:-/root/canary.pub}"

[[ $EUID == 0 ]] || { echo "run as root on Proxmox"; exit 1; }
[[ -f "$PUBKEY_FILE" ]] || { echo "missing public key: $PUBKEY_FILE"; exit 1; }
[[ ! -e "/etc/pve/qemu-server/$VMID.conf" ]] || { echo "VM $VMID already exists; refusing to touch it"; exit 1; }

mkdir -p "$(dirname "$IMG")"
if [[ ! -f "$IMG" ]]; then
  wget -q --show-progress -O "$IMG.tmp" \
    https://cloud-images.ubuntu.com/resolute/current/resolute-server-cloudimg-amd64.img
  mv "$IMG.tmp" "$IMG"
fi

qm create "$VMID" --name "$NAME" --ostype l26 --machine q35 --bios ovmf \
  --cpu host --sockets 1 --cores 2 --memory 3072 --balloon 0 \
  --net0 virtio,bridge=vmbr0,firewall=1,tag=20 \
  --scsihw virtio-scsi-single --agent enabled=1 --onboot 0
qm set "$VMID" --efidisk0 local-lvm:0,efitype=4m,pre-enrolled-keys=0
qm disk import "$VMID" "$IMG" local-lvm --format raw
UNUSED="$(qm config "$VMID" | awk -F': ' '/^unused[0-9]+:/{print $2; exit}')"
[[ -n "$UNUSED" ]] || { echo "could not find imported disk"; exit 1; }
qm set "$VMID" --virtio0 "$UNUSED,iothread=1,discard=on"
qm set "$VMID" --boot order=virtio0
# The cloud image's root filesystem is only 2.4G; grow before first boot so
# image pulls cannot trip kubelet's disk-pressure taint.
qm resize "$VMID" virtio0 20G
qm set "$VMID" --ide2 local-lvm:cloudinit
qm set "$VMID" --ciuser ubuntu --sshkeys "$PUBKEY_FILE" \
  --ipconfig0 "ip=$IP_CIDR,gw=$GATEWAY" --nameserver "$DNS" --ciupgrade 0
qm start "$VMID"
echo "CANARY_VM_STARTED $VMID ${IP_CIDR%/*}"