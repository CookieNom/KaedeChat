# syntax=docker/dockerfile:1.7
FROM node:22.23.1-bookworm-slim AS dependencies
ENV COREPACK_HOME=/opt/corepack
RUN corepack enable \
    && corepack prepare pnpm@10.34.0 --activate \
    && chmod -R a=rX /opt/corepack
WORKDIR /workspace
RUN chown node:node /workspace
USER node
COPY --chown=node:node package.json pnpm-lock.yaml ./
COPY --chown=node:node patches/ ./patches/
RUN pnpm install --frozen-lockfile

FROM dependencies AS development
COPY --chown=node:node . .
CMD ["pnpm", "dev"]

FROM dependencies AS build
COPY --chown=node:node . .
RUN pnpm build

FROM scratch AS static
COPY --from=build /workspace/build /

FROM nginx:1.31.11-alpine@sha256:25a0ee122bb000ec1286aa01f6dd34c8e01fb1a2c730e723398c513093cdc2c8 AS runtime
RUN apk upgrade --no-cache
COPY --from=build /workspace/build /srv/frontend
COPY --chmod=0644 nginx.conf /etc/nginx/nginx.conf
USER 10001:10001
ENTRYPOINT []
CMD ["nginx", "-g", "daemon off;"]
HEALTHCHECK --interval=10s --timeout=5s --start-period=10s --retries=3 \
    CMD ["wget", "-q", "-O", "/dev/null", "http://127.0.0.1:8080/"]
EXPOSE 8080
