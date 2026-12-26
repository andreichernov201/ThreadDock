#!/bin/sh
# Run inside the extracted, checksum-verified Debian source directory.
set -eu
recipe=$(dirname "$(realpath "$0")")
version=$(dpkg-parsechangelog --show-field Version)
test "$version" = 5.5.4-1
(cd .. && sha256sum --strict --check "$recipe/SHA256SUMS")
cmake -S . -B build -DCMAKE_BUILD_TYPE=Release -DCMAKE_INSTALL_PREFIX=/usr \
    -DBUILD_SHARED_LIBS=OFF -DBUILD_TRAINING_TOOLS=OFF -DBUILD_TESTS=OFF \
    -DOPENMP_BUILD=OFF -DENABLE_NATIVE=OFF -DCMAKE_INTERPROCEDURAL_OPTIMIZATION=OFF \
    -DDISABLE_ARCHIVE=ON -DDISABLE_CURL=ON -DGRAPHICS_DISABLED=ON \
    -DTESSDATA_PREFIX:PATH=/usr/share/tesseract-ocr/5
# The actual worker process sanitizes environment variables. Verify the engine
# has a compiled-in language directory and no optional network/archive support.
grep -Fxq '#define TESSDATA_PREFIX "/usr/share/tesseract-ocr/5"' build/config_auto.h
for capability in HAVE_LIBARCHIVE HAVE_LIBCURL; do
    if grep -Eq "^#define $capability([[:space:]]|$)" build/config_auto.h; then
        echo "Unexpected OCR capability: $capability" >&2
        exit 1
    fi
done
cmake --build build --target tesseract --parallel 4
root=../package
doc="$root/usr/share/doc/threaddock-tesseract"
data="$root/usr/share/threaddock-tesseract"
mkdir -p "$root/DEBIAN" "$root/usr/bin" "$doc" "$data/source"
install -m 755 build/bin/tesseract "$root/usr/bin/tesseract"
strip --strip-unneeded "$root/usr/bin/tesseract"
install -m 644 debian/copyright "$doc/"
install -m 644 LICENSE "$data/source/"
install -m 644 ../tesseract_*.dsc ../tesseract_*.tar.gz ../tesseract_*.tar.xz "$data/source/"
install -m 644 "$recipe"/build.sh "$recipe"/SHA256SUMS "$data/source/"
install -m 644 "$recipe"/check.py "$data/"
(cd "$root" && sha256sum usr/bin/tesseract) > "$data/binaries.sha256"
cat > "$root/DEBIAN/control" <<CONTROL
Package: threaddock-tesseract
Source: tesseract ($version)
Version: $version+threaddock1
Architecture: $(dpkg --print-architecture)
Section: graphics
Priority: optional
Maintainer: ThreadDock local build <build@threaddock.invalid>
Depends: libc6, libgcc-s1, libstdc++6, libleptonica6, tesseract-ocr-eng, tesseract-ocr-rus, tesseract-ocr-osd
Conflicts: tesseract-ocr
Homepage: https://github.com/tesseract-ocr/tesseract
Description: Local-only Tesseract OCR engine from pinned Debian source
CONTROL
dpkg-deb --root-owner-group --build "$root" ../threaddock-tesseract.deb
