#!/usr/bin/env bash
# NetBird + kube-proxy DNAT guard (mangle FORWARD only; legacy iptables view).
# Traffic routed from VPS into LAN VIPs on wt0 gets NetBird route mark 0x1bd21 in
# PREROUTING; kube-proxy then DNATs the VIP, and NetBird's mangle FORWARD rule
# `-i wt0 ctstate DNAT ! --mark 0x1bd20 -j DROP` drops it (0x1bd21 != 0x1bd20).
# Filter FORWARD needs no override: KUBE-ROUTER-FORWARD (netpol) then
# NETBIRD-RT-FWD-IN already ACCEPTs 192.168.20/24, 10.42/16, 10.43/16, and keeping
# mark 0x1bd21 preserves NetBird's own return-path MASQUERADE.
# NetBird rebuilds mangle chains on route/connect updates — timer re-applies every 15s.
set -u

exec 9>/run/netbird-dnat-fix.lock 2>/dev/null || exit 0
command -v flock >/dev/null 2>&1 && { flock -n 9 || exit 0; }

if command -v iptables-legacy >/dev/null 2>&1 && \
   iptables-legacy -t mangle -S FORWARD 2>/dev/null | grep -q -- '-i wt0 '; then
  IPT="iptables-legacy"
elif command -v iptables >/dev/null 2>&1 && \
     iptables -t mangle -S FORWARD 2>/dev/null | grep -q -- '-i wt0 '; then
  IPT="iptables"
else
  exit 0
fi

SPEC="-i wt0 -m conntrack --ctstate DNAT -j ACCEPT"

# Remove any earlier filter-FORWARD override so filter chain stays stock.
while $IPT -C FORWARD $SPEC 2>/dev/null; do
  $IPT -D FORWARD $SPEC 2>/dev/null || break
done

mangle_lines=$($IPT -t mangle -S FORWARD 2>/dev/null)
mangle_drop_idx=$(printf '%s\n' "$mangle_lines" | grep -n -- '-A FORWARD -i wt0 .*ctstate DNAT .* -j DROP' | head -1 | cut -d: -f1 || true)
if [ -n "$mangle_drop_idx" ]; then
  while $IPT -t mangle -C FORWARD $SPEC 2>/dev/null; do
    $IPT -t mangle -D FORWARD $SPEC 2>/dev/null || break
  done
  # line 1 is '-P FORWARD' header -> insert position is line number - 1 (immediately above DROP)
  pos=$((mangle_drop_idx - 1))
  if [ "$pos" -ge 1 ]; then
    $IPT -t mangle -I FORWARD "$pos" $SPEC
  fi
fi
