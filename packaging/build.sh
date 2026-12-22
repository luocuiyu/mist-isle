#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")/.."
version=$(python3 -B -c 'from mist_isle import __version__; print(__version__)')
root="$(mktemp -d)"
trap 'rm -rf -- "$root"' EXIT
chmod 755 "$root"
install -d "$root"/{DEBIAN,usr/{bin,lib/mist-isle,lib/systemd/user,share/applications,share/icons/hicolor/scalable/apps,share/doc/mist-isle}}
cat > "$root/DEBIAN/control" <<EOF
Package: mist-isle
Version: $version
Architecture: all
Section: net
Priority: optional
Maintainer: luocuiyu <luocuiyu@users.noreply.github.com>
Depends: python3 (>= 3.10), python3-requests, python3-qrcode, python3-png, python3-gi, gir1.2-gtk-3.0, gir1.2-webkit2-4.1, gir1.2-atspi-2.0, at-spi2-core, xdotool, xdg-utils, openssl (>= 3.0), ca-certificates, pkexec, systemd, dbus-user-session
Recommends: fonts-noto-cjk
Description: Mist Isle - Linux messaging console for WeChat and QQ
 Local desktop and OneBot adapters, conversation memory and signed updates.
EOF
cat > "$root/usr/bin/mist-isle" <<'EOF'
#!/bin/sh
exec /usr/bin/python3 -I -c 'import sys;sys.path.insert(0,"/usr/lib/mist-isle");from mist_isle.__main__ import main;main()' "$@"
EOF
chmod 755 "$root/usr/bin/mist-isle"
install -m755 packaging/install-update "$root/usr/lib/mist-isle/"
install -m644 packaging/mist-isle.service "$root/usr/lib/systemd/user/"
install -m644 packaging/mist-isle.desktop "$root/usr/share/applications/"
install -m644 mist_isle/gui/icon.svg "$root/usr/share/icons/hicolor/scalable/apps/mist-isle.svg"
install -m644 README.md "$root/usr/share/doc/mist-isle/"
while IFS= read -r -d '' file; do
  install -Dm644 "$file" "$root/usr/lib/mist-isle/$file"
done < <(find mist_isle -type f \( -name '*.py' -o -name '*.html' -o -name '*.css' -o -name '*.js' -o -name '*.svg' -o -name 'release.pub' \) -print0)
mkdir -p dist
dpkg-deb --root-owner-group -Zxz --build "$root" "dist/mist-isle_${version}_all.deb"
