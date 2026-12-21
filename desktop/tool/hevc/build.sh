#!/usr/bin/env bash
# Run from the repository root. Default: bundle the native sidecar.
# Browser modules: activate emsdk 4.0.23 and run this script with --wasm.
# Requires Python 3, curl, make, patch and pkg-config. Windows uses MSYS2 MINGW64.
set -euo pipefail
root=$PWD
source_dir="$root/desktop/tool/hevc"
jobs=$(bash "$(dirname "$0")/build-jobs.sh")
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
cd "$work"
python=python3
if ! python3 --version >/dev/null 2>&1; then python=python; fi

download() {
  curl -fsSL --retry 3 "$1" -o "$2"
  "$python" -c 'import hashlib,sys; sys.exit(hashlib.sha256(open(sys.argv[1],"rb").read()).hexdigest()!=sys.argv[2])' "$2" "$3"
}

download https://ffmpeg.org/releases/ffmpeg-8.1.4.tar.xz ffmpeg.tar.xz \
  8155bdaf6640bfcec206d543a152832d1737a225eb64edf7d9e4f912f0f04bac
download https://download.videolan.org/pub/videolan/dav1d/1.5.5/dav1d-1.5.5.tar.xz dav1d.tar.xz \
  ca96b1d0ba3f01f55de7231d775892b64994ba061aaeeaaa4f662a390b3abf9e
mkdir ffmpeg dav1d
tar xf ffmpeg.tar.xz -C ffmpeg --strip-components=1
tar xf dav1d.tar.xz -C dav1d --strip-components=1
# Share the compact HDR tables across desktop and browser. FFmpeg generates
# them at first decode and again when adaptive output dimensions change.
patch -d ffmpeg -p1 < "$source_dir/color-lut.patch"

if ! command -v meson >/dev/null || ! command -v ninja >/dev/null; then
  "$python" -m venv tools
  tools/bin/pip install meson==1.9.1 ninja==1.11.1.4
  export PATH="$work/tools/bin:$PATH"
fi
meson_options=(--prefix="$work/install" --libdir=lib --default-library=static --buildtype=release
  -Denable_tools=false -Denable_tests=false)
common=(--disable-everything --disable-programs --disable-network --disable-autodetect
  --disable-doc --disable-debug --disable-avdevice --disable-avfilter)
options=(--enable-libdav1d --disable-avformat
  --enable-decoder=hevc,vvc,h264,libdav1d,vp8,vp9,prores,mpeg4,mpeg2video,wmv1,wmv2,wmv3,vc1,aac,ac3,eac3,flac,mp3float,opus,vorbis,flv,h263,mp2float,wmav1,wmav2,pcm_s16le)
archives=(libavcodec/libavcodec.a libswscale/libswscale.a libswresample/libswresample.a libavutil/libavutil.a)
export PKG_CONFIG_PATH="$work/install/lib/pkgconfig${PKG_CONFIG_PATH:+:$PKG_CONFIG_PATH}"
if [[ ${1:-} == --wasm ]]; then
  export PKG_CONFIG_PATH="$work/install/lib/pkgconfig"
  common+=(--cc=emcc --cxx=em++ --ar=emar --nm=emnm --ranlib=emranlib --ld=emcc --target-os=none
    --arch=wasm32 --enable-cross-compile --disable-pthreads --disable-asm --pkg-config=pkg-config
    --extra-cflags=-msimd128 --enable-small)
  meson setup --cross-file "$source_dir/wasm.ini" build dav1d "${meson_options[@]}" -Dtrim_dsp=false -Denable_asm=false
  # The worker needs no SharedArrayBuffer. Emscripten supplies pthread stubs.
  sed -i.bak 's/-pthread//g' build/build.ninja
  ninja -C build -j"$jobs" install
  sed -i.bak 's/-pthread//g;s/-ldl//g' "$PKG_CONFIG_PATH/dav1d.pc"
  flags=(-O3 -msimd128 -I. --no-entry -sSTANDALONE_WASM=1 -sALLOW_MEMORY_GROWTH=1
    -sSTACK_SIZE=2097152 -sFILESYSTEM=0 -sERROR_ON_UNDEFINED_SYMBOLS=1)
  media="$root/frontend/src/lib/media"
  cd ffmpeg
  patch -p1 < "$source_dir/wasm-cms.patch"
  ./configure "${common[@]}" "${options[@]}"
  make -j"$jobs" "${archives[@]}"
  emcc "${flags[@]}" "$source_dir/decoder.c" "${archives[@]}" ../install/lib/libdav1d.a \
    -sMAXIMUM_MEMORY=402653184 -sEXPORTED_FUNCTIONS=_reserve_packet,_decode_packet -o video.wasm
  install -m 644 video.wasm "$media/video-decoder.wasm"

  # Keep legacy demuxing in its own module. Regular playback never fetches it.
  mkdir ../demux
  cd ../demux
  tar xf ../ffmpeg.tar.xz --strip-components=1
  ./configure "${common[@]}" --disable-swscale --disable-swresample \
    --enable-demuxer=avi,flv,asf,mpegps,mpegts,mov,matroska,mpegvideo \
    --enable-parser=mpeg4video,mpegvideo,h263,h264,hevc,vvc,aac,ac3,mpegaudio,vc1
  archives=(libavformat/libavformat.a libavcodec/libavcodec.a libavutil/libavutil.a)
  make -j"$jobs" "${archives[@]}"
  emcc "${flags[@]}" "$source_dir/demux.c" "${archives[@]}" \
    -sMAXIMUM_MEMORY=134217728 -sEXPORTED_FUNCTIONS=_reserve_file,_open_file,_stream_config,_next_packet -o demux.wasm
  install -m 644 demux.wasm "$media/video-demux.wasm"
  exit 0
fi

# The native sidecar rebuilds scaling graphs as playback adapts. Keep one
# HDR transform across size changes within its single decoder session.
patch -d ffmpeg -p1 < "$source_dir/native-lut.patch"

target=$(rustc -vV | tr -d '\r' | awk '/^host:/{print $2}')
if [[ ${KAEDE_CROSS_MAC_INTEL:-} == 1 ]]; then
  [[ $target == aarch64-apple-darwin ]]
  target=x86_64-apple-darwin
  meson_options+=(--cross-file "$source_dir/macos-intel.ini")
  options+=(--target-os=darwin --arch=x86_64 --enable-cross-compile --pkg-config=pkg-config)
  printf '%s\n' '#!/bin/sh' 'exec clang -arch x86_64 "$@"' > "$work/intel-cc"
  chmod +x "$work/intel-cc"
  export CC="$work/intel-cc"
fi
out="$root/desktop/tauri/src-tauri/kaede-hevc-$target"
libs=(-lm -lpthread)
# Only the native decoder links platform APIs. NVDEC loads the driver at runtime.
options+=(--enable-decoder=av1)
case "$target" in
  *windows*|*linux*)
    download https://codeload.github.com/FFmpeg/nv-codec-headers/tar.gz/refs/tags/n13.0.19.0 nv.tgz \
      86d15d1a7c0ac73a0eafdfc57bebfeba7da8264595bf531cf4d8db1c22940116
    tar xf nv.tgz
    make -C nv-codec-headers-n13.0.19.0 PREFIX="$work/install" install
    options+=(--enable-ffnvcodec --enable-cuda --enable-nvdec '--enable-hwaccel=*_nvdec')
    ;;
esac
case "$target" in
  *windows*)
    out="$out.exe"
    libs+=(-static -lbcrypt -ldxguid -luuid)
    options+=(--target-os=mingw32 --arch=x86_64 --enable-d3d11va '--enable-hwaccel=*_d3d11va,*_d3d11va2')
    ;;
  *apple*)
    export MACOSX_DEPLOYMENT_TARGET=11.0
    options+=(--enable-videotoolbox '--enable-hwaccel=*_videotoolbox')
    libs+=(-framework CoreFoundation -framework CoreVideo -framework CoreMedia -framework VideoToolbox -framework QuartzCore -framework CoreServices)
    ;;
  *linux*)
    options+=(--enable-vaapi '--enable-hwaccel=*_vaapi')
    libs+=(-ldl -lva-drm -lva)
    ;;
esac
if [[ $target == x86_64-* ]] && ! command -v nasm >/dev/null; then
  meson_options+=(-Denable_asm=false)
  options+=(--disable-x86asm)
fi
meson setup build dav1d "${meson_options[@]}"
ninja -C build -j"$jobs" install
cd ffmpeg
./configure --cc="${CC:-cc}" "${common[@]}" "${options[@]}"
# A missing SDK header can silently disable individual FFmpeg accelerators.
case "$target" in
  *windows*) required=(NVDEC D3D11VA2) ;;
  *apple*) required=(VIDEOTOOLBOX) ;;
  *linux*) required=(NVDEC VAAPI) ;;
  *) required=() ;;
esac
for backend in "${required[@]}"; do
  for codec in H264 HEVC; do
    grep -q "^#define CONFIG_${codec}_${backend}_HWACCEL 1$" config_components.h ||
      { echo "Missing $codec $backend decoder"; exit 1; }
  done
done
make -j"$jobs" "${archives[@]}"
"${CC:-cc}" -O2 -I. "$source_dir/decoder.c" "${archives[@]}" ../install/lib/libdav1d.a "${libs[@]}" -o "$out"
cp "$root/frontend/static/video-decoder-LICENSE.txt" "$root/desktop/tauri/src-tauri/FFmpeg-LICENSE.txt"
cd "$root"
"$python" desktop/tool/hevc/check.py "$out"
if [[ $target == *apple* ]]; then
  min_os=$(xcrun vtool -show-build "$out" | awk '$1 == "minos" { print $2 }')
  [[ $min_os == 11.0 || $min_os == 11.0.0 ]] || { echo "Unexpected decoder minimum OS: $min_os"; exit 1; }
fi
