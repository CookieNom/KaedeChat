#!/usr/bin/env bash
# Run from the repository root. Default: bundle the native sidecar.
# Browser modules: activate emsdk 4.0.23 and run this script with --wasm.
# Requires Python 3, curl, make and pkg-config. Windows uses MSYS2 MINGW64.
set -euo pipefail
root=$PWD
source_dir="$root/desktop/tool/hevc"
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
export PKG_CONFIG_PATH="$work/install/lib/pkgconfig"
if [[ ${1:-} == --wasm ]]; then
  common+=(--cc=emcc --cxx=em++ --ar=emar --nm=emnm --ranlib=emranlib --ld=emcc --target-os=none
    --arch=wasm32 --enable-cross-compile --disable-pthreads --disable-asm --pkg-config=pkg-config
    --extra-cflags=-msimd128 --enable-small)
  meson setup --cross-file "$source_dir/wasm.ini" build dav1d "${meson_options[@]}" -Dtrim_dsp=false -Denable_asm=false
  # The worker needs no SharedArrayBuffer. Emscripten supplies pthread stubs.
  sed -i.bak 's/-pthread//g' build/build.ninja
  ninja -C build -j4 install
  sed -i.bak 's/-pthread//g;s/-ldl//g' "$PKG_CONFIG_PATH/dav1d.pc"
  flags=(-O3 -msimd128 -I. --no-entry -sSTANDALONE_WASM=1 -sALLOW_MEMORY_GROWTH=1
    -sSTACK_SIZE=2097152 -sFILESYSTEM=0 -sERROR_ON_UNDEFINED_SYMBOLS=1)
  media="$root/frontend/src/lib/media"
  cd ffmpeg
  patch -p1 < "$source_dir/wasm-cms.patch"
  ./configure "${common[@]}" "${options[@]}"
  make -j4 "${archives[@]}"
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
  make -j4 "${archives[@]}"
  emcc "${flags[@]}" "$source_dir/demux.c" "${archives[@]}" \
    -sMAXIMUM_MEMORY=134217728 -sEXPORTED_FUNCTIONS=_reserve_file,_open_file,_stream_config,_next_packet -o demux.wasm
  install -m 644 demux.wasm "$media/video-demux.wasm"
  exit 0
fi

target=$(rustc -vV | tr -d '\r' | awk '/^host:/{print $2}')
out="$root/desktop/tauri/src-tauri/kaede-hevc-$target"
libs=(-lm -lpthread)
case "$target" in
  *windows*)
    out="$out.exe"
    libs+=(-static -lbcrypt)
    options+=(--target-os=mingw32 --arch=x86_64)
    ;;
  *apple*)
    export MACOSX_DEPLOYMENT_TARGET=11.0
    libs+=(-framework CoreFoundation -framework CoreVideo)
    ;;
  *linux*) libs+=(-ldl) ;;
esac
if [[ $target == x86_64-* ]] && ! command -v nasm >/dev/null; then
  meson_options+=(-Denable_asm=false)
  options+=(--disable-x86asm)
fi
meson setup build dav1d "${meson_options[@]}"
ninja -C build -j4 install
cd ffmpeg
./configure --cc="${CC:-cc}" "${common[@]}" "${options[@]}"
make -j4 "${archives[@]}"
"${CC:-cc}" -O2 -I. "$source_dir/decoder.c" "${archives[@]}" ../install/lib/libdav1d.a "${libs[@]}" -o "$out"
cp "$root/frontend/static/video-decoder-LICENSE.txt" "$root/desktop/tauri/src-tauri/FFmpeg-LICENSE.txt"
cd "$root"
"$python" desktop/tool/hevc/check.py "$out"
if [[ $target == *apple* ]]; then
  min_os=$(xcrun vtool -show-build "$out" | awk '$1 == "minos" { print $2 }')
  [[ $min_os == 11.0 || $min_os == 11.0.0 ]] || { echo "Unexpected decoder minimum OS: $min_os"; exit 1; }
fi
