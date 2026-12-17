#!/bin/sh
# Only the nginx master reads the root-only include. Never pass a key on argv.
set -eu
umask 077
key=$(cat /etc/gnuvil-ai/polystrata/api-key)
case "$key" in
    *[!0-9a-fA-F]*) exit 1 ;;
esac
[ "${#key}" -eq 64 ]
printf 'proxy_set_header Authorization "Bearer %s";\n' "$key" > /run/gnuvil-polystrata-lan-proxy/auth.conf
