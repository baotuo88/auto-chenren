FROM debian:bookworm-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends openvpn iproute2 iptables curl ca-certificates \
    && rm -rf /var/lib/apt/lists/*

COPY entrypoint.sh /usr/local/bin/vpn-entrypoint
COPY healthcheck.sh /usr/local/bin/vpn-healthcheck
RUN chmod 0755 /usr/local/bin/vpn-entrypoint /usr/local/bin/vpn-healthcheck

ENTRYPOINT ["/usr/local/bin/vpn-entrypoint"]
