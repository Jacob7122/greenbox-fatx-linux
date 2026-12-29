# Software inside the Greenbox AppImage

Greenbox itself is under the MIT License. The AppImage also carries these, unmodified:

| Software | Licence | Source code |
| --- | --- | --- |
| Qt 6, PySide6 and Shiboken6 | LGPL-3.0 (used under this option) | https://code.qt.io/cgit/pyside/pyside-setup.git and https://download.qt.io/official_releases/ |
| Python | PSF License, plus the licences of its bundled libraries | https://github.com/python/cpython |
| python-build-standalone (the Python build used) | MPL-2.0 for the build scripts | https://github.com/astral-sh/python-build-standalone |
| jeepney | MIT | https://gitlab.com/takluyver/jeepney |
| AppImage type 2 runtime | MIT, with its own bundled libraries | https://github.com/AppImage/type2-runtime |

Licence texts: LGPL-3.0 and GPL-3.0 are at https://www.gnu.org/licenses/ .

You may replace the Qt libraries with your own build, as the LGPL allows. Unpack the AppImage with
`./Greenbox-*.AppImage --appimage-extract`, swap the files in
`squashfs-root/usr/python/lib/python3.*/site-packages/PySide6/`, then run `squashfs-root/AppRun`.
