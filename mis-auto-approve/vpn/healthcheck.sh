#!/bin/sh
set -eu

ip route get 192.168.9.9 | grep -q 'dev tun0'
curl --noproxy '*' --fail --silent --show-error \
  --max-time 5 --output /dev/null \
  http://192.168.9.9/MIS/Public/Default.aspx
