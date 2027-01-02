# syntax=docker/dockerfile:1.7
FROM ghcr.io/astral-sh/uv:0.11.8 AS uv
FROM python:3.12.16-slim@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76 AS python-base

FROM python-base AS tooling
COPY --from=uv /uv /uvx /bin/
RUN apt-get update \
    && apt-get install --no-install-recommends -y ffmpeg libvips42 util-linux \
    && rm -rf /var/lib/apt/lists/*
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PROJECT_ENVIRONMENT=/opt/venv
WORKDIR /workspace

FROM tooling AS dependencies
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-install-project

FROM dependencies AS development
COPY . .
RUN uv sync --locked
ENV PATH="/opt/venv/bin:$PATH" PYTHONUNBUFFERED=1
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--reload", "--ws-max-size", "1048576", "--no-access-log"]

FROM tooling AS production-dependencies
COPY pyproject.toml uv.lock ./
COPY app app
# rembg uses scikit-image processing, not its sample photos and download
# examples. Exclude those examples (including a signed URL) before COPY.
RUN uv sync --locked --no-dev --no-editable \
    && rm -rf /opt/venv/lib/python*/site-packages/skimage/data

# Kaede uses libvips for JPEG, PNG, GIF and WebP. Pillow handles other
# accepted formats. Keep unrelated document and scientific loaders out of
# the runtime and register the shared library in the Debian inventory.
FROM python-base AS vips
RUN apt-get update && apt-get install --no-install-recommends -y \
    build-essential meson pkg-config libglib2.0-dev libexpat1-dev libexif-dev \
    libjpeg-dev libpng-dev libwebp-dev liblcms2-dev libhwy-dev
ADD --checksum=sha256:a2eb91459bd12bbe25c5a76e186efb410f56291bec4b8939a40f80228c153464 \
    https://github.com/libvips/libvips/releases/download/v8.19.0/vips-8.19.0.tar.xz /tmp/vips.tar.xz
WORKDIR /src
RUN tar -xf /tmp/vips.tar.xz --strip-components=1 \
    && meson setup build --prefix=/usr --buildtype=release --wrap-mode=nodownload \
        -Dauto_features=disabled -Dmodules=disabled -Dcplusplus=false -Dtests=false \
        -Dtools=false -Dexamples=false -Dpo=false -Dman=false -Dhighway=enabled \
        -Djpeg=enabled -Dpng=enabled -Dwebp=enabled -Dexif=enabled -Dlcms=enabled \
        -Dzlib=enabled -Dppm=false -Dqoi=false -Danalyze=false -Dradiance=false \
    && meson compile -C build -j 4 \
    && meson install -C build --destdir=/pkg --tags runtime --strip \
    && install -Dm644 LICENSE /pkg/usr/share/doc/libvips42/copyright \
    && mkdir /pkg/DEBIAN debian && touch debian/control \
    && deps=$(dpkg-shlibdeps -O /pkg/usr/lib/*/libvips.so.*.*.*) \
    && printf '%s\n' 'Package: libvips42' 'Source: vips' 'Version: 8.19.0-1kaede1' \
        "Architecture: $(dpkg --print-architecture)" 'Maintainer: KaedeChat' \
        "Depends: ${deps#shlibs:Depends=}" \
        'Description: libvips with KaedeChat image codecs' > /pkg/DEBIAN/control \
    && dpkg-deb --build /pkg /tmp/vips.deb

# Verify upstream release signatures before refreshing the checksum.
# Keep Debian's FFmpeg epoch and derive the version from the pinned source.
FROM python-base AS ffmpeg
WORKDIR /src
RUN apt-get update && apt-get install --no-install-recommends -y \
    build-essential nasm pkg-config libdav1d-dev libwebp-dev libx264-dev libzimg-dev zlib1g-dev
ADD --checksum=sha256:1a4d394ae63d190a526cd052eb4415c156b5c5e2df37efab41a7de0b8fde2433 \
    https://ffmpeg.org/releases/ffmpeg-9.1.tar.xz /tmp/ffmpeg.tar.xz
RUN tar -xf /tmp/ffmpeg.tar.xz --strip-components=1 \
    && export DEB_BUILD_MAINT_OPTIONS=hardening=+all \
    && ./configure --prefix=/usr --disable-doc --disable-debug --disable-autodetect \
        --extra-cflags="$(dpkg-buildflags --get CPPFLAGS) $(dpkg-buildflags --get CFLAGS)" \
        --extra-ldflags="$(dpkg-buildflags --get LDFLAGS)" \
        --disable-network --disable-ffplay --disable-outdevs --disable-indevs --enable-indev=lavfi \
        --disable-protocols --enable-protocol=file,pipe --enable-zlib --enable-gpl \
        --disable-v4l2-m2m --disable-filter=zmq,azmq,drawgraph,adrawgraph,v360,stereo3d,showfreqs,showvolume,waveform,headphone,dctdnoiz \
        --enable-libdav1d --enable-libwebp --enable-libx264 --enable-libzimg \
        --disable-encoders --enable-encoder=aac,libwebp,libx264,mpeg4,rawvideo,wrapped_avframe \
    && make -j4 ffmpeg ffprobe \
    && install -Dm755 -t /pkg/usr/bin ffmpeg ffprobe \
    && install -Dm644 LICENSE.md /pkg/usr/share/doc/ffmpeg/copyright \
    && install -m644 COPYING.* /pkg/usr/share/doc/ffmpeg/ \
    && mkdir /pkg/DEBIAN debian && touch debian/control \
    && deps=$(dpkg-shlibdeps -O /pkg/usr/bin/ffmpeg /pkg/usr/bin/ffprobe) \
    && printf '%s\n' 'Package: ffmpeg' "Version: 7:$(cat RELEASE)-0kaede2" \
        "Architecture: $(dpkg --print-architecture)" 'Maintainer: KaedeChat' \
        "Depends: ${deps#shlibs:Depends=}" \
        'Description: FFmpeg for file-based media processing' > /pkg/DEBIAN/control \
    && dpkg-deb --build /pkg /tmp/ffmpeg.deb

FROM python-base AS runtime
# Numba's OpenMP worker pool needs libgomp independently of the media codecs.
# The container runtime mounts volumes. Drop the unused setuid mount helpers.
RUN --mount=from=vips,source=/tmp/vips.deb,target=/tmp/vips.deb \
    --mount=from=ffmpeg,source=/tmp/ffmpeg.deb,target=/tmp/ffmpeg.deb \
    apt-get update --error-on=any \
    && apt-get upgrade -y --no-install-recommends \
    && apt-get install --no-install-recommends -y /tmp/ffmpeg.deb /tmp/vips.deb libgomp1 util-linux \
    && dpkg --purge mount \
    && python -m pip uninstall -y pip \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY --from=production-dependencies /opt/venv /opt/venv
COPY app app
COPY alembic.ini ./
COPY migrations migrations
COPY scripts scripts
RUN chmod -R a=rX app migrations scripts && chmod a=r alembic.ini
RUN useradd --create-home --uid 10001 --shell /usr/sbin/nologin kaede
ENV PATH="/opt/venv/bin:$PATH" PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
ENV NUMBA_CACHE_DIR=/tmp/numba
# Each API worker imports NumPy. Avoid a host-sized BLAS pool per process.
ENV OPENBLAS_NUM_THREADS=1
ARG KAEDE_SOFTWARE_VERSION=development
ENV KAEDE_SOFTWARE_VERSION=${KAEDE_SOFTWARE_VERSION}
USER kaede
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--ws-max-size", "1048576", "--no-access-log"]
