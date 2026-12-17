#!/bin/bash
# VM operator only. Stage the unit without starting or enabling it.
set -euo pipefail
cd "$(dirname "$0")"
unit=gnuvil-polystrata-lan-proxy
conf=/etc/gnuvil-ai/polystrata-lan-proxy.conf
if systemctl is-active --quiet "$unit"; then
  echo 'Stop the LAN proxy in a maintenance window before reinstalling.' >&2
  exit 1
fi
test -f /etc/gnuvil-ai/polystrata/api-key
for pair in "lease_proxy.py:/etc/gnuvil-ai/polystrata/lease_proxy.py" "nginx.conf:$conf" "lan-auth.sh:/etc/gnuvil-ai/polystrata/lan-auth.sh" "$unit.service:/etc/systemd/system/$unit.service"; do
  dst=${pair#*:}
  if [[ -e "$dst" ]]; then
    # Allow only the original, unmodified manual-start unit to migrate automatically.
    if [[ $dst == "/etc/systemd/system/$unit.service" && ! -L $dst ]] &&
       [[ $(sha256sum "$dst" | cut -d' ' -f1) == 1bb11e4b21087dc669da0d1ab0b886b2289b51303d5eccdbba2ebda30b736113 ]]; then
      continue
    fi
    cmp "${pair%%:*}" "$dst" || { echo "Review existing $dst first" >&2; exit 1; }
  fi
done
install -m 0600 lease_proxy.py /etc/gnuvil-ai/polystrata/lease_proxy.py
install -m 0600 nginx.conf "$conf"
install -m 0700 lan-auth.sh /etc/gnuvil-ai/polystrata/lan-auth.sh
install -m 0644 "$unit.service" /etc/systemd/system/
systemctl daemon-reload
systemd-analyze verify "/etc/systemd/system/$unit.service"
# Exercise the same preflight with transient directories. No listener or service start.
systemd-run --quiet --wait --collect -p "RuntimeDirectory=$unit" -p RuntimeDirectoryMode=0700 \
  -p "CacheDirectory=$unit" /bin/sh -ec \
  '/bin/sh /etc/gnuvil-ai/polystrata/lan-auth.sh && /usr/sbin/nginx -t -c /etc/gnuvil-ai/polystrata-lan-proxy.conf'
