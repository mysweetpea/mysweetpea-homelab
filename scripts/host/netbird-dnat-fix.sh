#!/usr/bin/env bash
# Netbird + kube-proxy DNAT fix: kube-proxy ORs 0x4000 into the connmark,
# breaking Netbird's exact-mark DROP rule for DNAT'd traffic on wt0.
# Insert ACCEPT at top of mangle FORWARD (inbound-only rule, safe above MSS clamp).
# Idempotent.
if ! iptables -t mangle -C FORWARD -i wt0 -m conntrack --ctstate DNAT -j ACCEPT 2>/dev/null; then
  iptables -t mangle -I FORWARD 1 -i wt0 -m conntrack --ctstate DNAT -j ACCEPT
  echo "[$(date)] netbird-dnat-fix: rule inserted at position 1"
else
  echo "[$(date)] netbird-dnat-fix: rule already present"
fi
