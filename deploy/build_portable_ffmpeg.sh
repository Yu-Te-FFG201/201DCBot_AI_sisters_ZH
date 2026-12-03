#!/usr/bin/env bash
# Run on Ubuntu 22.04 with a native and a MinGW x86-64 compiler.
set -euo pipefail

version=8.1.4
checksum=8155bdaf6640bfcec206d543a152832d1737a225eb64edf7d9e4f912f0f04bac
out=$(realpath -m "${1:?Usage: bash deploy/build_portable_ffmpeg.sh OUTPUT_DIR}")
mkdir -p "$out"
cd "$out"
archive=ffmpeg-$version.tar.xz
if [[ ! -f $archive ]]; then
    curl --fail --location --retry 2 --output "$archive" "https://ffmpeg.org/releases/$archive"
fi
printf '%s  %s\n' "$checksum" "$archive" | sha256sum --check
tar -xf "$archive"
source_dir=$out/ffmpeg-$version

common=(
    --disable-autodetect --disable-gpl --disable-nonfree --enable-version3
    --disable-doc --disable-ffplay --disable-ffprobe --disable-debug
    --disable-encoders --enable-encoder=pcm_s16le
    --disable-decoders
    '--enable-decoder=aac,aac_latm,ac3,alac,eac3,flac,mp2,mp3,opus,pcm_*,vorbis,wavpack,wmalossless,wmapro,wmav1,wmav2'
    --disable-muxers --enable-muxer=pcm_s16le,null
    --disable-filters --enable-filter=abuffer,abuffersink,aformat,anull,aresample,atrim,sine,trim
    --disable-indevs --enable-indev=lavfi --disable-outdevs
)

build() (
    target=$1
    binary=$2
    shift 2
    mkdir -p "$out/build-$target" "$out/$target"
    cd "$out/build-$target"
    "$source_dir/configure" "${common[@]}" "$@"
    make -j"${JOBS:-2}" "$binary"
    strip_tool=strip
    if [[ $target = windows ]]; then strip_tool=x86_64-w64-mingw32-strip; fi
    "$strip_tool" -o "$out/$target/$binary" "$binary"
    cp "$source_dir/COPYING.LGPLv3" "$out/$target/FFmpeg-LICENSE.txt"
    cp "$source_dir/COPYING.GPLv3" "$out/$target/FFmpeg-GPLv3.txt"
    cp ffbuild/config.mak "$out/$target/FFmpeg-BUILD.txt"
)

build linux ffmpeg --enable-openssl
build windows ffmpeg.exe --enable-cross-compile --cross-prefix=x86_64-w64-mingw32- \
    --target-os=mingw32 --arch=x86_64 --enable-schannel --extra-ldflags=-static

cp -L /usr/lib/x86_64-linux-gnu/libopus.so.0 "$out/linux/libopus.so.0"
cp /usr/share/doc/libopus0/copyright "$out/linux/Opus-LICENSE.txt"
