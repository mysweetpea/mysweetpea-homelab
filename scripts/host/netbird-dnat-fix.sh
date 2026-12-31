#!/usr/bin/env bash
# NetBird + kube-proxy DNAT guard (legacy iptables netfilter view).
# kube-proxy ORs 0x4000 into connmark, breaking NetBird's exact-mark 0x1bd20 match
# so DNAT'd traffic arriving on wt0 hits NetBird's mangle DROP and filter FORWARD
# `-i wt0 -j DROP`. NetBird rebuilds these chains on connect/route updates, which
# wipes one-shot rules — netbird-dnat-fix.timer re-applies this script every 15s.
# Idempotent; preserves MSSCLAMP and kube-router NetworkPolicy ordering.
set -u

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

mangle_lines=$($IPT -t mangle -S FORWARD 2>/dev/null)
mangle_drop_idx=$(printf '%s\n' "$mangle_lines" | grep -n -- '-A FORWARD -i wt0 .*ctstate DNAT .* -j DROP' | head -1 | cut -d: -f1 || true)
if [ -n "$mangle_drop_idx" ]; then
  while $IPT -t mangle -C FORWARD $SPEC 2>/dev/null; do
    $IPT -t mangle -D FORWARD $SPEC 2>/dev/null || break
  done
  # line 1 is '-P FORWARD' header, so header line N corresponds to insert position N-1
  pos=$((mangle_drop_idx - 1))
  if [ "$pos" -ge 1 ]; then
    $IPT -t mangle -I FORWARD "$pos" $SPEC
  fi
fi

filter_lines=$($IPT -S FORWARD 2>/dev/null)
f_drop_idx=$(printf '%s\n' "$filter_lines" | grep -n -- '-A FORWARD -i wt0 -j DROP' | head -1 | cut -d: -f1 || true)
if [ -n "$f_drop_idx" ]; then
  while $IPT -C FORWARD $SPEC 2>/dev/null; do
    $IPT -D FORWARD $SPEC 2>/dev/null || break
  done
  pos=$((f_drop_idx - 1))
  if [ "$pos" -ge 1 ]; then
    $IPT -I FORWARD "$pos" $SPEC
  fi
  # Drop legacy misplaced bare ACCEPT sitting below DROP (unreachable).
  f_bare_idx=$(printf '%s\n' "$filter_lines" | grep -n -- '^-A FORWARD -i wt0 -j ACCEPT$' | tail -1 | cut -d: -f1 || true)
  if [ -n "$f_bare_idx" ] && [ "$f_bare_idx" -gt "$f_drop_idx" ]; then
    $IPT -D FORWARD -i wt0 -j ACCEPT 2>/dev/null || true
  fi
fi
