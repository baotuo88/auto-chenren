#!/bin/sh
set -eu
umask 077

if [ ! -s /etc/openvpn/CusMade.ovpn ] || [ ! -s /run/secrets/openvpn_auth ]; then
  echo 'Missing VPN profile or account file. See README.md.' >&2
  exit 1
fi

# Block company traffic on every interface except the tunnel, including while
# OpenVPN reconnects. Other destinations retain the normal Docker default route.
iptables -C OUTPUT -d 192.168.9.0/24 ! -o tun0 -j REJECT 2>/dev/null ||
  iptables -A OUTPUT -d 192.168.9.0/24 ! -o tun0 -j REJECT

# Keep the administrator's mounted profile unchanged. Command-line options
# supply the account file and restrict the tunnel to the documented subnet.
exec openvpn --config /etc/openvpn/CusMade.ovpn \
  --dev tun0 \
  --auth-user-pass /run/secrets/openvpn_auth \
  --auth-nocache \
  --auth-retry nointeract \
  --route-nopull \
  --route 192.168.9.0 255.255.255.0
