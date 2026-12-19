#!/usr/bin/env bash
# Optional isolated VVC conformance probe. It installs no runtime component.
set -euo pipefail
jobs=$(bash "$(dirname "$0")/build-jobs.sh")
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
cd "$work"
curl -fsSL --retry 3 https://codeload.github.com/fraunhoferhhi/vvdec/tar.gz/refs/tags/v3.3.0 -o vvdec.tar.gz
curl -fsSL --retry 3 https://www.itu.int/wftp3/av-arch/jvet-site/bitstream_exchange/VVC/FDIS/8b420_A_Bytedance_2.zip -o fixture.zip
sha256sum -c <<'CHECKSUMS'
8b09dbd3e3ea76972a6a2fb59e96b81a9c953f414e69f8a1b5a23eeca5bc2600  vvdec.tar.gz
8f0b7d8e3d5e341155c5c1208fc80a7ddaa8a9b932efad0945ad344c34fabe45  fixture.zip
CHECKSUMS
mkdir vvdec
tar xf vvdec.tar.gz -C vvdec --strip-components=1
unzip fixture.zip -d fixture
cmake -G Ninja -S vvdec -B build -DCMAKE_BUILD_TYPE=Release
ninja -C build -j"$jobs" vvdecapp
vvdec/bin/release-static/vvdecapp -b fixture/8b420_A_Bytedance_2.bit -md5 da63784a3f1adb4eb171a0207e7c8d0f
