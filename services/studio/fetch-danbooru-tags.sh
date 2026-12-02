#!/bin/sh
# Downloads the Danbooru tag list behind Image AI Studio's tag autocomplete into Studio's state folder.
# Source: DominikDoom/a1111-sd-webui-tagcomplete (MIT), tags/danbooru.csv pinned to a commit, checked
# by size and by its Git blob hash (git hash-object). Studio picks it up after a restart.
#   sudo sh services/studio/fetch-danbooru-tags.sh
set -eu
[ "$(id -u)" -eq 0 ] || { echo 'Run with sudo' >&2; exit 1; }
state=/srv/ai-data/state/studio
target="$state/danbooru_tags.csv"
commit=209b1dd76b69e95ba6b1619ea5d13e68446607b7
size=3518020
blob=7a3cba59a8cd75bad45b0097338f8f882714a040
[ -d "$state" ] || { echo "Run services/studio/setup-data.sh first" >&2; exit 1; }
if [ -f "$target" ] && [ "$(git hash-object "$target")" = "$blob" ]; then
    echo "OK (already installed) $target"; exit 0
fi
part=$(mktemp)
trap 'rm -f "$part"' EXIT
curl -fL --proto =https --retry 3 --retry-delay 5 -o "$part" \
    "https://raw.githubusercontent.com/DominikDoom/a1111-sd-webui-tagcomplete/$commit/tags/danbooru.csv"
[ "$(stat -c %s "$part")" = "$size" ] || { echo "Size mismatch" >&2; exit 1; }
[ "$(git hash-object "$part")" = "$blob" ] || { echo "Hash mismatch" >&2; exit 1; }
install -m 0644 -o 1000 -g 1000 "$part" "$target"
echo "Installed $target. Restart Studio (portal) to load it."
