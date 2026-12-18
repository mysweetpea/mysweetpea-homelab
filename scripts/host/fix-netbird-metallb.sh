#!/bin/bash
# NetBird's hairpin-DNAT guard (-i wt0 --ctstate DNAT ! --mark 0x1bd20 -j DROP)
# kills kube-proxy DNAT'd traffic to MetalLB VIPs because KUBE-MARK-MASQ ORs
# mark bit 0x4000, breaking NetBird's exact-mark match. Insert an ACCEPT
# before the guard (idempotent).
RULE_SPEC='-t mangle -i wt0 -m conntrack --ctstate DNAT -j ACCEPT'
iptables -t mangle -C FORWARD $RULE_SPEC 2>/dev/null || iptables -t mangle -I FORWARD 3 $RULE_SPEC
