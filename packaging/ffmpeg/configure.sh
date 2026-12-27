#!/bin/sh
# Run from the unpacked Debian source tree. No system libraries by autodetection.
set -eu
./configure --prefix=/usr --toolchain=hardened --extra-version=0+deb13u1-threaddock1 \
    --disable-debug --disable-doc --disable-ffplay --disable-autodetect \
    --disable-network --disable-protocols --enable-protocol=file,pipe,crypto \
    --disable-devices --enable-indev=lavfi \
    --disable-librist --disable-libxml2 --disable-mbedtls \
    --enable-gpl --enable-libx264 --enable-libwebp --enable-libzimg --enable-zlib \
    --enable-libdav1d --enable-libvpx --enable-libopus --enable-libmp3lame --enable-ffnvcodec --enable-nvenc \
    --disable-encoders \
    --enable-encoder=aac,libopus,libmp3lame,flac,pcm_s16le,gif,wrapped_avframe,ffv1,rawvideo,mjpeg,png,libwebp,libx264,h264_nvenc,libvpx_vp9
