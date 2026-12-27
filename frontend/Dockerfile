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

FROM caddy:2.11.9-alpine@sha256:003a97808e781aa9f7e75cc2f43d34d461099031faf5e20faefb9f61126836f0 AS runtime
RUN apk upgrade --no-cache
COPY --from=build /workspace/build /srv/frontend
COPY Caddyfile /etc/caddy/Caddyfile
ENV XDG_CONFIG_HOME=/tmp/config XDG_DATA_HOME=/tmp/data
USER 10001:10001
EXPOSE 8080
