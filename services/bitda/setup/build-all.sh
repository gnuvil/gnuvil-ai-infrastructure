#!/usr/bin/env bash
# Build every env in order inside ONE container (fewer Docker calls on a VM whose Docker stalls under I/O).
# Resumable: envs with .bitda-ok are skipped, so a stop/start (lease yield) just continues.
for e in ${ENVS:-hy21 hy20 mva skt}; do
  [ -f /bitda/envs/$e/.bitda-ok ] && { echo "== skip $e (ok)"; continue; }
  echo "== $(date +%T) build $e"
  if bash /bitda/setup/env-$e.sh > /bitda/runs/build-$e.log 2>&1; then
    touch /bitda/envs/$e/.bitda-ok; echo "== $(date +%T) ok $e"
  else
    echo "== $(date +%T) FAILED $e: $(tail -3 /bitda/runs/build-$e.log | tr '\n' ' ' | cut -c1-300)"
  fi
done
echo "== $(date +%T) ALL DONE"
