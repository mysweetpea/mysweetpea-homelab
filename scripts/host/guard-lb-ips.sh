#!/bin/bash
# Guard: MetalLB pool /32s must never live on the master NIC (ens18).
# ARP-squatting LB IPs on the master blackholes routed traffic (VPS->LB) that
# belongs to the real LB owner node. Found post-crash 2026-09-26; source of the
# boot-time re-add never identified, so this guard self-heals + alerts.
# NOTE: ip -o addr fields: $1=idx: $2=if $3=inet $4=addr/prefix $5=scope $6=global
STALE="$(ip -o addr show ens18 | awk '$3 == "inet" && $4 ~ /\/32$/ {print $4}' | sed 's#/32##')"
[ -z "$STALE" ] && exit 0
for ip in $STALE; do ip addr del "$ip/32" dev ens18 2>/dev/null; done
MSG="Node C guard: flushed stale LB /32s from ens18: $STALE (source unknown - investigate)"
curl -s -X POST -H "X-Gotify-Key: $(cat /root/.gotify-backup-token)" -H "Content-Type: application/json" \
  -d "{\"title\":\"Node C LB-IP guard fired\",\"message\":\"$MSG\",\"priority\":8}" \
  http://10.43.11.212/message >/dev/null
logger -t lbip-guard "$MSG"
