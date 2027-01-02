# syntax=docker/dockerfile:1.7
# CloudNativePG uses both instance managers even on a single-architecture operator.
FROM golang:1.27.5-trixie@sha256:9e90ede802d84ae4c908cea5ebd9751386bd5c925d94e51c45b38844341e4e50 AS build
ENV GOTOOLCHAIN=local CGO_ENABLED=0
WORKDIR /src
ADD --checksum=sha256:5fa239050608d264ebbb85f86ae2887523122a2b06b146d75fdf294b3cc2a09d \
    https://codeload.github.com/cloudnative-pg/cloudnative-pg/tar.gz/refs/tags/v1.31.0 /tmp/cnpg.tar.gz
RUN tar xzf /tmp/cnpg.tar.gz --strip-components=1 \
    && go mod edit -require=golang.org/x/net@v0.65.0 \
        -require=go.opentelemetry.io/otel/exporters/otlp/otlplog/otlploggrpc@v0.24.0 \
        -require=go.opentelemetry.io/otel/exporters/otlp/otlplog/otlploghttp@v0.24.0 \
    && go list -mod=mod -deps ./cmd/manager >/dev/null \
    && echo 'dbacd83ae7dd0c48b1e8672ec46141176547b612cd10ab1e9f0851584e56583a  go.mod' | sha256sum -c - \
    && echo 'e66975c8e34f0c1c97770beca74657d893dfc6d71be1303f2924b96520612bd0  go.sum' | sha256sum -c -
ARG TARGETARCH
RUN --network=none set -e; for arch in amd64 arm64; do \
        GOARCH="$arch" go build -p 4 -trimpath -mod=readonly \
            -ldflags '-s -w -X github.com/cloudnative-pg/cloudnative-pg/pkg/versions.buildCommit=54fbfc4b2-kaede' \
            -o "/out/operator/manager_$arch" ./cmd/manager; \
    done; ln -s "operator/manager_$TARGETARCH" /out/manager

FROM gcr.io/distroless/static-debian13:nonroot@sha256:8ce6dd87e9823c5b48dcfb2c8604714ccb351ce59607327bcc4957448da279b5
WORKDIR /
COPY --from=build /out/ /
COPY --from=build /src/licenses /licenses
COPY --from=build /src/LICENSE /licenses/LICENSE
USER 65532:65532
ENTRYPOINT ["/manager"]
