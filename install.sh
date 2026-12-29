#!/usr/bin/env bash
# Installs Greenbox for the current user under ~/.local. Safe to run again.
set -euo pipefail

die() { echo "install.sh: $*" >&2; exit 1; }
[[ ${EUID} -ne 0 ]] || die "run this as your normal user, not root"
[[ ${HOME:-} == /* ]] || die "HOME is not set"

src=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
base="$HOME/.local"
app="$base/share/greenbox"
manifest="$app/install-manifest"
launcher="$base/bin/greenbox"
desktop="$base/share/applications/greenbox.desktop"
icon="$base/share/icons/hicolor/scalable/apps/greenbox.svg"

for f in greenbox/__main__.py greenbox/icon.svg packaging/greenbox.desktop; do
  [[ -f "$src/$f" ]] || die "missing $f"
done
python=/usr/bin/python3
[[ -x $python ]] || python=$(command -v python3) || die "python3 not found"
"$python" -c 'import sys; sys.exit(sys.version_info < (3, 11))' || die "Python 3.11 or newer is needed"

# Without our manifest, anything already at these paths belongs to someone else.
if [[ ! -f $manifest ]]; then
  for f in "$app" "$launcher" "$desktop" "$icon"; do
    [[ ! -e $f && ! -L $f ]] || die "$f exists and was not installed by this script; move it first"
  done
fi

# Remember which folders we create, so uninstall can remove them if empty.
created=()
make_dir() {
  [[ -d $1 ]] && return
  make_dir "$(dirname -- "$1")"
  mkdir -- "$1"
  created+=("$1")
}
for f in "$launcher" "$desktop" "$icon"; do make_dir "$(dirname -- "$f")"; done
mkdir -p -- "$app"
touch -- "$manifest"
for d in "${created[@]}"; do printf '%s\n' "${d#"$base"}" >> "$manifest"; done

rm -rf -- "$app/greenbox.new"
cp -R -- "$src/greenbox" "$app/greenbox.new"
find "$app/greenbox.new" -type d -name __pycache__ -prune -exec rm -rf -- {} +
rm -rf -- "$app/greenbox"
mv -- "$app/greenbox.new" "$app/greenbox"

cat > "$launcher" <<EOF
#!$python
import sys
from pathlib import Path
sys.path[0] = str(Path(__file__).resolve().parent.parent / "share" / "greenbox")
from greenbox.__main__ import main
sys.exit(main())
EOF
chmod 755 "$launcher"
install -m644 -- "$src/greenbox/icon.svg" "$icon"
# Use the full path: desktop sessions often lack ~/.local/bin in PATH.
exec_path=${launcher//%/%%}
exec_path=${exec_path//\$/'\\$'}
while IFS= read -r line; do
  [[ $line == Exec=greenbox ]] && line="Exec=\"$exec_path\""
  printf '%s\n' "$line"
done < "$src/packaging/greenbox.desktop" > "$desktop"

if command -v update-desktop-database >/dev/null && [[ -f $base/share/applications/mimeinfo.cache ]]; then
  update-desktop-database "$base/share/applications" || true
fi

echo "Installed Greenbox. Start it from the app menu or run: $launcher"
[[ :$PATH: == *":$base/bin:"* ]] || echo "Note: $base/bin is not in your PATH."
"$python" -c 'import PySide6' 2>/dev/null || echo "Note: the window needs PySide6 (Arch: pyside6)."
"$python" -c 'import gi' 2>/dev/null || echo "Note: opening physical drives needs PyGObject (Arch: python-gobject)."
