#!/usr/bin/env bash
# Removes what install.sh added under ~/.local, and nothing else.
set -euo pipefail

die() { echo "uninstall.sh: $*" >&2; exit 1; }
[[ ${EUID} -ne 0 ]] || die "run this as your normal user, not root"
[[ ${HOME:-} == /* ]] || die "HOME is not set"

base="$HOME/.local"
app="$base/share/greenbox"
manifest="$app/install-manifest"
if [[ ! -f $manifest ]]; then
  echo "Greenbox was not installed by install.sh; nothing removed."
  exit 0
fi
mapfile -t created < "$manifest"

rm -f -- "$base/bin/greenbox" "$base/share/applications/greenbox.desktop" \
  "$base/share/icons/hicolor/scalable/apps/greenbox.svg"
rm -rf -- "$app/greenbox" "$app/greenbox.new"
rm -f -- "$manifest"
rmdir -- "$app" 2>/dev/null || echo "Kept $app: it holds other files."
# Deepest first; rmdir leaves any folder that is in use.
for ((i = ${#created[@]} - 1; i >= 0; i--)); do
  d=${created[i]}
  [[ $d != *..* ]] && rmdir -- "$base$d" 2>/dev/null || true
done
echo "Greenbox removed."
