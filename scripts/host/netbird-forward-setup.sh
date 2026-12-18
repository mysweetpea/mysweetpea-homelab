#!/bin/bash
# Accept Netbird traffic in INPUT (for local LoadBalancer IPs)
iptables-legacy -C INPUT -i wt0 -j ACCEPT 2>/dev/null || iptables-legacy -I INPUT 1 -i wt0 -j ACCEPT
# Accept Netbird forwarded traffic (BEFORE kube-router netpol)
iptables-legacy -C FORWARD -i wt0 -j ACCEPT 2>/dev/null || iptables-legacy -I FORWARD 1 -i wt0 -j ACCEPT
# Accept Netbird DNAT'd traffic in mangle FORWARD (BEFORE Netbird's DROP)
iptables-legacy -t mangle -C FORWARD -i wt0 -j ACCEPT 2>/dev/null || iptables-legacy -t mangle -I FORWARD 3 -i wt0 -j ACCEPT
# SNAT return traffic
iptables-legacy -t nat -C POSTROUTING -o wt0 -j MASQUERADE 2>/dev/null || iptables-legacy -t nat -A POSTROUTING -o wt0 -j MASQUERADE
