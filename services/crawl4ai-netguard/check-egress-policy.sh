#!/bin/sh
set -eu

iptables -w -C OUTPUT -j QACEY_PUBLIC_EGRESS
iptables -w -C QACEY_PUBLIC_EGRESS -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT
iptables -w -C QACEY_PUBLIC_EGRESS -p udp -d 127.0.0.11 --dport 53 -j ACCEPT
iptables -w -C QACEY_PUBLIC_EGRESS -p tcp -d 127.0.0.11 --dport 53 -j ACCEPT
iptables -w -C QACEY_PUBLIC_EGRESS -d 10.0.0.0/8 -j REJECT
iptables -w -C QACEY_PUBLIC_EGRESS -d 127.0.0.0/8 -j REJECT
iptables -w -C QACEY_PUBLIC_EGRESS -d 169.254.0.0/16 -j REJECT
iptables -w -C QACEY_PUBLIC_EGRESS -d 172.16.0.0/12 -j REJECT
iptables -w -C QACEY_PUBLIC_EGRESS -d 192.168.0.0/16 -j REJECT

ip6tables -w -C OUTPUT -j QACEY_PUBLIC_EGRESS
ip6tables -w -C QACEY_PUBLIC_EGRESS -d fc00::/7 -j REJECT
ip6tables -w -C QACEY_PUBLIC_EGRESS -d fe80::/10 -j REJECT
ip6tables -w -C QACEY_PUBLIC_EGRESS -d 2000::/3 -j RETURN
ip6tables -w -C QACEY_PUBLIC_EGRESS -j REJECT
