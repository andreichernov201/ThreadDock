#!/bin/sh
# Run in the compiled FFmpeg source tree with the signed-index files one level up.
set -eu
recipe=$(dirname "$(realpath "$0")")
source_version=$(dpkg-parsechangelog --show-field Version)
test "$source_version" = '7:7.1.6-0+deb13u1'
(cd .. && sha256sum --check "$recipe/SHA256SUMS")

for feature in NETWORK LIBRIST LIBXML2 MBEDTLS; do
    grep -Fxq "#define CONFIG_${feature} 0" config.h
done
for feature in DASH_DEMUXER IMF_DEMUXER; do
    grep -Fxq "#define CONFIG_${feature} 0" config_components.h
done
root=../package
doc="$root/usr/share/doc/threaddock-ffmpeg"
data="$root/usr/share/threaddock-ffmpeg"
# Debian slim removes /usr/share/doc/* except copyright on installation.
# Keep the source, license texts and mandatory verifier in package data.
mkdir -p "$root/DEBIAN" "$root/usr/bin" "$doc" "$data/source"
install -m 755 ffmpeg ffprobe "$root/usr/bin/"
install -m 644 debian/copyright "$doc/"
install -m 644 COPYING.GPLv2 LICENSE.md "$data/source/"
# Ship the corresponding FFmpeg source, exact Debian series and local recipe.
install -m 644 ../ffmpeg_*.dsc ../ffmpeg_*.tar.xz ../ffmpeg_*.tar.xz.asc "$data/source/"
install -m 644 "$recipe"/*.sh "$recipe"/check.py "$recipe"/SHA256SUMS "$data/source/"
(cd "$root" && sha256sum usr/bin/ffmpeg usr/bin/ffprobe) > "$data/binaries.sha256"
cat > "$root/DEBIAN/control" <<EOF
Package: threaddock-ffmpeg
Source: ffmpeg ($source_version)
Version: $source_version+threaddock1
Architecture: $(dpkg --print-architecture)
Section: video
Priority: optional
Maintainer: ThreadDock local build <build@threaddock.invalid>
Depends: libc6, libdav1d7, libmp3lame0, libopus0, libvpx9, libwebp7, libx264-164, libzimg2, zlib1g
Conflicts: ffmpeg
Homepage: https://ffmpeg.org/
Description: ThreadDock local-only FFmpeg and ffprobe (custom Debian source rebuild)
EOF
dpkg-deb --root-owner-group --build "$root" ../threaddock-ffmpeg.deb
