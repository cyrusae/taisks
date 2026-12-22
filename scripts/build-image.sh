#!/bin/sh
# Skaffold's custom build step: build on the BuildKit pod on Babbage.
#
# Skaffold sets IMAGE (name and tag), PUSH_IMAGE, PLATFORMS and BUILD_CONTEXT.
# The builder is the buildx remote builder from cyrusae/infra
# (infrastructure/buildkit/README.md); TAISKS_BUILDER overrides its name.
set -eu

builder="${TAISKS_BUILDER:-babbage}"
platforms="${PLATFORMS:-linux/amd64}"

if [ "${PUSH_IMAGE:-true}" = "true" ]; then
  output=--push
else
  output=--load
fi

exec docker buildx build \
  --builder "$builder" \
  --platform "$platforms" \
  --tag "$IMAGE" \
  "$output" \
  "${BUILD_CONTEXT:-.}"
