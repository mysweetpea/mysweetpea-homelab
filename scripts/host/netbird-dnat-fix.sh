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

LOCK="${MSP_DNAT_LOCK:-/run/netbird-dnat-fix.lock}"
exec 9>"$LOCK" 2>/dev/null || exit 0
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
ipt() { "$IPT" -w 5 "$@"; }

# Remove any earlier filter-FORWARD override so filter chain stays stock.
while ipt -C FORWARD $SPEC 2>/dev/null; do
  ipt -D FORWARD $SPEC 2>/dev/null || break
done

# Delete our rule FIRST, then count current DROP position so reruns are a true fixed point.
while ipt -t mangle -C FORWARD $SPEC 2>/dev/null; do
  ipt -t mangle -D FORWARD $SPEC 2>/dev/null || break
done

pos=$(ipt -t mangle -S FORWARD 2>/dev/null | awk '
  /^-A FORWARD / { n++ }
  /-A FORWARD -i wt0 .*ctstate DNAT .* -j DROP/ { print n; exit }
')
case "${pos:-}" in
  ''|*[!0-9]*) exit 0 ;;
esac
if [ "$pos" -ge 1 ]; then
  ipt -t mangle -I FORWARD "$pos" $SPEC
fi
