# syntax=docker/dockerfile:1.7
# Temporary rebuild of Prometheus 3.17.0 with patched Go, x/net and OTLP.
FROM golang:1.27.5-trixie@sha256:9e90ede802d84ae4c908cea5ebd9751386bd5c925d94e51c45b38844341e4e50 AS build
ENV GOTOOLCHAIN=local GOWORK=off CGO_ENABLED=0
WORKDIR /src
ADD --checksum=sha256:a55fa2e4434299eea144768fa77a6eef0d3bda52db35927e5b2d48d9bf2383d1 \
    https://codeload.github.com/prometheus/prometheus/tar.gz/refs/tags/v3.17.0 /tmp/prometheus.tar.gz
ADD --checksum=sha256:7ccce00ce1179e1b9efb28c82b63b6bed11b6503be9a371cb364f6be9cb84d01 \
    https://github.com/prometheus/prometheus/releases/download/v3.17.0/prometheus-web-ui-3.17.0.tar.gz /tmp/ui.tar.gz
RUN tar xzf /tmp/prometheus.tar.gz --strip-components=1 \
    && tar xzf /tmp/ui.tar.gz -C web/ui \
    && scripts/compress_assets.sh \
    && go mod edit -require=golang.org/x/net@v0.65.0 \
        -require=go.opentelemetry.io/otel/exporters/otlp/otlptrace@v1.48.0 \
        -require=go.opentelemetry.io/otel/exporters/otlp/otlptrace/otlptracehttp@v1.48.0 \
        -require=go.opentelemetry.io/otel/exporters/otlp/otlptrace/otlptracegrpc@v1.48.0 \
    && go list -deps -mod=mod -tags netgo,builtinassets,timetzdata ./cmd/prometheus ./cmd/promtool >/dev/null \
    && echo 'e3fbafe8d55ac2853f7b6a55d4c070114216b2026496baa45491ff0527bc2940  go.mod' | sha256sum -c - \
    && echo '61a834094c483f3cd676be6f30079993ec067b6040fdda0dd8ace41aae7899bc  go.sum' | sha256sum -c -
RUN --network=none go build -p 4 -trimpath -mod=readonly -tags netgo,builtinassets,timetzdata \
    -ldflags="-s -w -X github.com/prometheus/common/version.Version=$(cat VERSION) -X github.com/prometheus/common/version.Revision=09044a3c117f4690a75518ae0ef591a9c7181939" \
    -o /out/ ./cmd/prometheus ./cmd/promtool
RUN mkdir -p /rootfs/etc/prometheus /rootfs/prometheus /rootfs/tmp \
    && cp documentation/examples/prometheus.yml /rootfs/etc/prometheus/ \
    && grep '^nobody:' /etc/passwd > /rootfs/etc/passwd \
    && grep '^nogroup:' /etc/group > /rootfs/etc/group \
    && chown -R 65534:65534 /rootfs/etc/prometheus /rootfs/prometheus \
    && chmod 0775 /rootfs/prometheus && chmod 1777 /rootfs/tmp

FROM scratch
COPY --from=build /rootfs/ /
COPY --from=build /etc/ssl/certs/ca-certificates.crt /etc/ssl/certs/
COPY --from=build /src/LICENSE /src/NOTICE /
COPY --from=build /out/ /bin/
WORKDIR /prometheus
USER nobody
EXPOSE 9090
VOLUME ["/prometheus"]
ENTRYPOINT ["/bin/prometheus"]
CMD ["--config.file=/etc/prometheus/prometheus.yml", "--storage.tsdb.path=/prometheus"]
