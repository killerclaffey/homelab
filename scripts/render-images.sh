#!/usr/bin/env bash
set -euo pipefail
scratch=$(mktemp -d)
trap 'rm -rf "${scratch}"' EXIT
mkdir -p "${scratch}/base" "${scratch}/node_modules/js-yaml"
git archive "${1}" kubernetes | tar -x -C "${scratch}/base"
export NODE_PATH="${scratch}/node_modules"
export PATH="${scratch}/linux-amd64:${PATH}"
# Pin the parser and Helm without installing packages into the runner image.
curl -fsSL --retry 2 --max-time 45 https://registry.npmjs.org/js-yaml/-/js-yaml-4.1.1.tgz -o "${scratch}/yaml.tgz"
echo "948181607d4fb62dde7b9e04a62d89b20e62cd0c5659ceb711bc31768d00436f  ${scratch}/yaml.tgz" | sha256sum -c
tar -xzf "${scratch}/yaml.tgz" --strip-components=1 -C "${NODE_PATH}/js-yaml"
curl -fsSL --retry 2 --max-time 60 https://get.helm.sh/helm-v3.19.0-linux-amd64.tar.gz -o "${scratch}/helm.tgz"
echo "a7f81ce08007091b86d8bd696eb4d86b8d0f2e1b9f6c714be62f82f96a594496  ${scratch}/helm.tgz" | sha256sum -c
tar -xzf "${scratch}/helm.tgz" -C "${scratch}" linux-amd64/helm
node scripts/test-render-images.cjs
node scripts/render-images.cjs "${scratch}/base" "${1}"
