#!/bin/sh
set -eu

readonly IPV4_CHAIN=QACEY_PUBLIC_EGRESS
readonly IPV6_CHAIN=QACEY_PUBLIC_EGRESS

# Docker retains a service network namespace across ordinary container restarts.
if /usr/local/sbin/check-egress-policy.sh >/dev/null 2>&1; then
    exec sleep infinity
fi

iptables -w -N "${IPV4_CHAIN}"
iptables -w -A "${IPV4_CHAIN}" -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT
# Docker's embedded resolver is the only permitted loopback destination.
iptables -w -A "${IPV4_CHAIN}" -p udp -d 127.0.0.11 --dport 53 -j ACCEPT
iptables -w -A "${IPV4_CHAIN}" -p tcp -d 127.0.0.11 --dport 53 -j ACCEPT

# IANA non-global, local, documentation, benchmarking, and multicast ranges.
for network in \
    0.0.0.0/8 \
    10.0.0.0/8 \
    100.64.0.0/10 \
    127.0.0.0/8 \
    169.254.0.0/16 \
    172.16.0.0/12 \
    192.0.0.0/24 \
    192.0.2.0/24 \
    192.88.99.0/24 \
    192.168.0.0/16 \
    198.18.0.0/15 \
    198.51.100.0/24 \
    203.0.113.0/24 \
    224.0.0.0/4 \
    240.0.0.0/4
do
    iptables -w -A "${IPV4_CHAIN}" -d "${network}" -j REJECT
done
iptables -w -A "${IPV4_CHAIN}" -j RETURN

ip6tables -w -N "${IPV6_CHAIN}"
ip6tables -w -A "${IPV6_CHAIN}" -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT
for network in \
    ::/128 \
    ::1/128 \
    ::ffff:0:0/96 \
    64:ff9b::/96 \
    64:ff9b:1::/48 \
    100::/64 \
    2001:db8::/32 \
    2002::/16 \
    fc00::/7 \
    fe80::/10 \
    ff00::/8
do
    ip6tables -w -A "${IPV6_CHAIN}" -d "${network}" -j REJECT
done
ip6tables -w -A "${IPV6_CHAIN}" -d 2000::/3 -j RETURN
ip6tables -w -A "${IPV6_CHAIN}" -j REJECT

# Install the jumps only after both complete chains have been prepared.
iptables -w -A OUTPUT -j "${IPV4_CHAIN}"
ip6tables -w -A OUTPUT -j "${IPV6_CHAIN}"

/usr/local/sbin/check-egress-policy.sh
exec sleep infinity
