# syntax=docker/dockerfile:1
FROM node:22-alpine@sha256:4e5e4d771c83a7427bf92fa7706b43a3bb0e0374ff2583319a4af2e46e05e694 AS build
WORKDIR /web
COPY package.json package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY . .
RUN npm run build

# Unprivileged nginx (ADR-0018): runs as uid 101 and listens on 8080, so the
# container needs no root and no capabilities.
FROM nginxinc/nginx-unprivileged:1.31-alpine@sha256:b5047b9b76845eac124358373c6852377c52e4b05834a47647e955dd91cb8f1e
# Base packages patched at build time, so a fixed CVE doesn't wait for the next upstream image
# (2026-11-24: brotli-libs; CI's image scan fails on a fixable CRITICAL, S-08). Back to uid 101 after.
USER root
RUN apk upgrade --no-cache
USER 101
COPY nginx.conf /etc/nginx/conf.d/default.conf
COPY security-headers.conf /etc/nginx/security-headers.conf
COPY upstreams.conf /etc/nginx/upstreams.conf
COPY --from=build /web/dist /usr/share/nginx/html
EXPOSE 8080
