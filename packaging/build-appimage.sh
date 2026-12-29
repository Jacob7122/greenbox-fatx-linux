#!/usr/bin/env bash
# Builds the Greenbox AppImage from files you have already downloaded.
# Usage: packaging/build-appimage.sh DOWNLOADS OUTPUT_DIR
# DOWNLOADS holds python/ (python-build-standalone, install_only_stripped), wheels/
# (PySide6_Essentials, shiboken6, jeepney), tool/ (appimagetool) and runtime/ (type2-runtime).
set -euo pipefail
here=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
dl=$(cd -- "$1" && pwd); mkdir -p -- "$2"; out=$(cd -- "$2" && pwd)
version=$(sed -n 's/^__version__ = "\(.*\)"/\1/p' "$here/greenbox/__init__.py")
work=$(mktemp -d); trap 'rm -rf -- "$work"' EXIT
app="$work/Greenbox.AppDir"
mkdir -p "$app/usr/share/licenses"

tar -xzf "$dl"/python/cpython-*.tar.gz -C "$app/usr"           # -> usr/python
py="$app/usr/python"; lib=$(echo "$py"/lib/python3.*)
site="$lib/site-packages"
for wheel in "$dl"/wheels/*.whl; do
  "$py/bin/python3" -I -m zipfile -e "$wheel" "$site"
done

# Parts Greenbox never uses.
rm -rf "$lib"/{test,idlelib,tkinter,turtledemo,ensurepip,lib2to3} "$site"/pip* "$py"/{include,share} \
  "$py"/lib/{libtcl*,libtk*,tcl*,tk*,itcl*,thread*,pkgconfig} "$lib"/lib-dynload/_tkinter*
q="$site/PySide6"
rm -rf "$q"/Qt/{qml,translations,metatypes,resources,libexec} "$q"/{assistant,designer,linguist,lupdate,lrelease,qmllint,qmlls,qmlformat,balsam,balsamui,svgtoqml,scripts,typesystems,include,glue,doc,support/generate_pyi} "$q"/*.pyi
for module in "$q"/Qt*.abi3.so; do
  case $(basename "$module" .abi3.so) in QtCore|QtGui|QtWidgets|QtSvg|QtDBus|QtNetwork) ;; *) rm "$module" ;; esac
done
rm -f "$q"/Qt/lib/libQt6{Qml,Quick,Designer,Labs,Help,Test,Sql,PrintSupport,Concurrent,EglFS,ShaderTools,UiTools}*
rm -rf "$q"/Qt/plugins/{qmltooling,qmllint,designer,sqldrivers,printsupport,egldeviceintegrations,networkinformation,tls,platforms/libqeglfs*,platforms/libqlinuxfb*,platforms/libqvnc*,platforms/libqvkkhr*}

rm -f "$q"/Qt/plugins/imageformats/libqpdf.so "$q"/Qt/plugins/platforminputcontexts/libqtvirtualkeyboard*.so
rm -f "$q"/Qt/lib/libQt6{Pdf,QuickTimeline,VirtualKeyboard}*

cp -R "$here/greenbox" "$site/greenbox"
find "$app" -name __pycache__ -type d -prune -exec rm -rf {} +
cp "$here/LICENSE" "$app/usr/share/licenses/Greenbox-LICENSE"
cp "$here/packaging/THIRD-PARTY.md" "$app/usr/share/licenses/"
[[ -f "$lib/LICENSE.txt" ]] && cp "$lib/LICENSE.txt" "$app/usr/share/licenses/Python-LICENSE.txt"

cp "$here/packaging/greenbox.desktop" "$here/greenbox/icon.svg" "$app/"
mv "$app/icon.svg" "$app/greenbox.svg"
QT_QPA_PLATFORM=offscreen "$py/bin/python3" -I -B - "$app/greenbox.svg" "$app/.DirIcon" <<'EOF'
import sys
from PySide6.QtCore import Qt
from PySide6.QtGui import QGuiApplication, QImage, QPainter
from PySide6.QtSvg import QSvgRenderer
app = QGuiApplication([])
image = QImage(256, 256, QImage.Format_ARGB32)
image.fill(Qt.transparent)
painter = QPainter(image)
QSvgRenderer(sys.argv[1]).render(painter)
painter.end()
sys.exit(not image.save(sys.argv[2], "PNG"))
EOF
cat > "$app/AppRun" <<'EOF'
#!/bin/sh
here=${APPDIR:-$(dirname "$(readlink -f "$0")")}
exec "$here/usr/python/bin/python3" -I -B -m greenbox "$@"
EOF
chmod 755 "$app/AppRun"

# Every library left must find its neighbours: report what the system has to supply.
find "$q" "$site/shiboken6" -name '*.so*' -type f -print0 | xargs -0 -n1 ldd 2>/dev/null \
  | awk '/not found/ {print $1}' | sort -u > "$work/missing"
[[ ! -s $work/missing ]] || { echo "libraries not found here:"; cat "$work/missing"; }

chmod +x "$dl"/tool/appimagetool-*.AppImage
target="$out/Greenbox-$version-x86_64.AppImage"
ARCH=x86_64 "$dl"/tool/appimagetool-*.AppImage --appimage-extract-and-run --no-appstream \
  --runtime-file "$dl"/runtime/runtime-x86_64 "$app" "$target"
chmod 755 "$target"
(cd "$out" && sha256sum "$(basename "$target")" > "$(basename "$target").sha256")
ls -lh "$target"
