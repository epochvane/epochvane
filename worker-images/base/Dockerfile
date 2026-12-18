FROM node:25-slim

ARG OPENCODE_VERSION=1.18.29

RUN apt-get update \
 && apt-get install --yes --no-install-recommends git ca-certificates make \
 && rm -rf /var/lib/apt/lists/* \
 && npm install --global "opencode-ai@${OPENCODE_VERSION}" \
 && npm cache clean --force

USER node
WORKDIR /workspace
