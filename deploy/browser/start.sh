#!/bin/sh
set -eu
# Container network namespace only. Cover redirects, subresources and DNS changes.
nft -f - <<'RULES'
table inet slavik {
  chain outbound {
    type filter hook output priority 0; policy drop;
    ct state established,related accept
    oifname "lo" tcp dport 9377 drop
    oifname "lo" accept
    ip daddr { 0.0.0.0/8, 10.0.0.0/8, 100.64.0.0/10, 127.0.0.0/8, 169.254.0.0/16, 172.16.0.0/12, 192.0.0.0/24, 192.0.2.0/24, 192.168.0.0/16, 198.18.0.0/15, 198.51.100.0/24, 203.0.113.0/24, 224.0.0.0/3 } drop
    meta nfproto ipv4 tcp dport { 80, 443 } accept
  }
}
RULES
exec setpriv --bounding-set=-all --no-new-privs node --max-old-space-size=256 server.js
