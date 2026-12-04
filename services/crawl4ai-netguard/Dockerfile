FROM python:3.13-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends iptables \
    && rm -rf /var/lib/apt/lists/*

COPY apply-egress-policy.sh check-egress-policy.sh /usr/local/sbin/
RUN chmod 0555 /usr/local/sbin/apply-egress-policy.sh \
    /usr/local/sbin/check-egress-policy.sh

ENTRYPOINT ["/usr/local/sbin/apply-egress-policy.sh"]
