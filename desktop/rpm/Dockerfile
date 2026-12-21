# RHEL 10 ABI baseline; EPEL supplies Tauri's WebKitGTK 4.1 and tray libraries.
FROM almalinux:10

RUN dnf install -y dnf-plugins-core epel-release \
    && dnf config-manager --set-enabled crb \
    && dnf install -y \
      alsa-lib-devel clang cmake curl-minimal dbus-devel file gcc gcc-c++ git \
      gtk3-devel libappindicator-gtk3-devel librsvg2-devel libva-devel libxcb-devel \
      make meson ninja-build nasm patch python3 xz openssl-devel pkgconf-pkg-config pulseaudio-libs-devel \
      systemd-devel tar unzip webkit2gtk4.1-devel \
    && dnf clean all

ARG RUST_VERSION
ARG TAURI_CLI_VERSION
ENV PATH="/root/.cargo/bin:${PATH}" CC=clang CXX=clang++ CARGO_INCREMENTAL=0
RUN curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs -o /tmp/rustup.sh \
    && sh /tmp/rustup.sh -y --profile minimal --default-toolchain "${RUST_VERSION}" \
    && rm -f /tmp/rustup.sh

ADD --checksum=sha256:6864602a34292aa6f2ad40ae019eebe5c1064d6c623fe20696a8a8974067e60b https://github.com/tauri-apps/tauri/releases/download/tauri-cli-v${TAURI_CLI_VERSION}/cargo-tauri-x86_64-unknown-linux-gnu.tgz /tmp/tauri.tgz
RUN tar xzf /tmp/tauri.tgz -C /root/.cargo/bin cargo-tauri \
    && rm /tmp/tauri.tgz && test "$(cargo tauri --version)" = "tauri-cli ${TAURI_CLI_VERSION}"

WORKDIR /build
COPY --from=hevc . desktop/tool/hevc/
COPY --from=assets video-decoder-LICENSE.txt frontend/static/
RUN mkdir -p desktop/tauri/src-tauri \
    && bash desktop/tool/hevc/build.sh \
    && mv desktop/tauri/src-tauri /opt/decoder
WORKDIR /workspace/desktop/tauri
