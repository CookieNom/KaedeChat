# syntax=docker/dockerfile:1.7
# Temporary rebuild of LiveKit 1.14.1 with patched Go, x/net and OTLP.
FROM golang:1.27.5-trixie@sha256:9e90ede802d84ae4c908cea5ebd9751386bd5c925d94e51c45b38844341e4e50 AS build
ENV GOTOOLCHAIN=local CGO_ENABLED=0
WORKDIR /src
ADD --checksum=sha256:89382b8770c6da8e1ee1f5b61144582b152fe42ecc12ccb35b7bba9508767f73 \
    https://codeload.github.com/livekit/livekit/tar.gz/refs/tags/v1.14.1 /tmp/livekit.tar.gz
RUN tar xzf /tmp/livekit.tar.gz --strip-components=1 \
    && go mod edit -require=golang.org/x/net@v0.65.0 \
        -require=go.opentelemetry.io/otel/exporters/otlp/otlptrace@v1.48.0 \
        -require=go.opentelemetry.io/otel/exporters/otlp/otlptrace/otlptracehttp@v1.48.0 \
    && go list -deps -mod=mod -tags timetzdata ./cmd/server >/dev/null \
    && echo '84226351c99f66b3de6bc7d584595434cc2e250e67566ad9e0d0ce0228183c99  go.mod' | sha256sum -c - \
    && echo 'c558b3328b8a6a36a3278fd62e8ccd128940e9630d881a19d1ccf9f24ade5fdc  go.sum' | sha256sum -c -
RUN --network=none go build -p 4 -trimpath -mod=readonly -tags timetzdata -o /livekit-server ./cmd/server

FROM scratch
COPY --from=build /etc/ssl/certs/ca-certificates.crt /etc/ssl/certs/
COPY --from=build /src/LICENSE /src/NOTICE /
COPY --from=build /livekit-server /livekit-server
ENTRYPOINT ["/livekit-server"]
