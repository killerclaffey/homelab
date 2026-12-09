#!/usr/bin/env bash
# ==============================================================================
# Script: setup-vault-ghostfolio.sh
# Purpose: Pre-populate HashiCorp Vault with Ghostfolio app & registry pull secrets
#          required by ExternalSecret
# Vault Path: secret/homelab/ghostfolio (kv v2 engine)
# Note: PostgreSQL database & credentials are managed locally in-cluster by CloudNative-PG (CNPG)
# ==============================================================================

set -euo pipefail

export VAULT_ADDR="${VAULT_ADDR:-https://vault.apps.okd.claffey.cloud}"
VAULT_PATH="secret/homelab/ghostfolio"
REGISTRY_HOST="registry.apps.okd.claffey.cloud"

echo "=================================================================="
echo "            Ghostfolio Vault Secrets Setup Helper                 "
echo "=================================================================="
echo "Target Secret Path : ${VAULT_PATH}"
echo "------------------------------------------------------------------"

generate_secret() {
  length="${1:-64}"
  if command -v openssl >/dev/null 2>&1; then
    openssl rand -hex "$((length / 2))"
  else
    tr -dc 'a-zA-Z0-9' </dev/urandom | head -c "$length"
  fi
}

ACCESS_TOKEN_SALT="${ACCESS_TOKEN_SALT:-}"
if [ -z "${ACCESS_TOKEN_SALT}" ]; then
  GENERATED_SALT=$(generate_secret 64)
  read -rp "Enter ACCESS_TOKEN_SALT (press Enter to auto-generate): " INPUT_SALT
  ACCESS_TOKEN_SALT="${INPUT_SALT:-$GENERATED_SALT}"
fi

JWT_SECRET_KEY="${JWT_SECRET_KEY:-}"
if [ -z "${JWT_SECRET_KEY}" ]; then
  GENERATED_JWT=$(generate_secret 64)
  read -rp "Enter JWT_SECRET_KEY (press Enter to auto-generate): " INPUT_JWT
  JWT_SECRET_KEY="${INPUT_JWT:-$GENERATED_JWT}"
fi

REDIS_PASSWORD="${REDIS_PASSWORD:-}"
if [ -z "${REDIS_PASSWORD}" ]; then
  GENERATED_REDIS=$(generate_secret 32)
  read -rsp "Enter REDIS_PASSWORD (press Enter to auto-generate): " INPUT_REDIS
  echo ""
  REDIS_PASSWORD="${INPUT_REDIS:-$GENERATED_REDIS}"
fi

DOCKERCONFIGJSON="${DOCKERCONFIGJSON:-}"
if [ -z "${DOCKERCONFIGJSON}" ]; then
  for AUTH_FILE in "${REGISTRY_AUTH_FILE:-}" "${XDG_RUNTIME_DIR:-}/containers/auth.json" "${HOME}/.config/containers/auth.json" "${HOME}/.docker/config.json"; do
    if [ -n "${AUTH_FILE}" ] && [ -f "${AUTH_FILE}" ]; then
      DOCKERCONFIGJSON=$(python3 -c '
import json, sys
host, path = sys.argv[1], sys.argv[2]
with open(path) as f:
    data = json.load(f)
entry = data.get("auths", {}).get(host)
if entry:
    print(json.dumps({"auths": {host: entry}}))
' "${REGISTRY_HOST}" "${AUTH_FILE}" 2>/dev/null || true)
      if [ -n "${DOCKERCONFIGJSON}" ]; then
        echo "Loaded ${REGISTRY_HOST} credentials from ${AUTH_FILE}"
        break
      fi
    fi
  done
fi

if [ -z "${DOCKERCONFIGJSON}" ]; then
  read -rp "Enter GitLab Registry username or deploy token user for ${REGISTRY_HOST}: " REG_USER
  read -rsp "Enter GitLab Registry password or deploy token: " REG_PASS
  echo ""
  DOCKERCONFIGJSON=$(python3 -c '
import base64, json, sys
host, user, pw = sys.argv[1], sys.argv[2], sys.argv[3]
auth = base64.b64encode(f"{user}:{pw}".encode()).decode()
print(json.dumps({"auths": {host: {"username": user, "password": pw, "auth": auth}}}))
' "${REGISTRY_HOST}" "${REG_USER}" "${REG_PASS}")
fi

echo "------------------------------------------------------------------"
echo "Writing secrets to Vault path: ${VAULT_PATH}..."

if command -v oc >/dev/null 2>&1 && oc whoami >/dev/null 2>&1; then
  echo "Using 'oc exec' into Vault pod (vault-0)..."

  VAULT_TOKEN="${VAULT_TOKEN:-}"
  if [ -z "${VAULT_TOKEN}" ]; then
    VAULT_TOKEN=$(oc get secret -n vault vault-unseal-keys -o jsonpath='{.data.ROOT_TOKEN}' 2>/dev/null | base64 -d 2>/dev/null || true)
  fi
  if [ -z "${VAULT_TOKEN}" ]; then
    VAULT_TOKEN=$(oc get secret -n vault vault-unseal-keys -o jsonpath='{.data.VAULT_DEV_ROOT_TOKEN_ID}' 2>/dev/null | base64 -d 2>/dev/null || true)
  fi
  if [ -z "${VAULT_TOKEN}" ]; then
    VAULT_TOKEN=$(oc get secret -n vault vault-unseal-keys -o jsonpath='{.data.vault-root-token}' 2>/dev/null | base64 -d 2>/dev/null || true)
  fi

  if [ -z "${VAULT_TOKEN}" ]; then
    read -rsp "Enter Vault Token (or Root Token): " VAULT_TOKEN
    echo ""
  fi

  oc exec -i -n vault vault-0 -c vault -- env VAULT_ADDR="http://127.0.0.1:8200" VAULT_TOKEN="${VAULT_TOKEN}" vault kv put "${VAULT_PATH}" \
    access-token-salt="${ACCESS_TOKEN_SALT}" \
    jwt-secret-key="${JWT_SECRET_KEY}" \
    redis-password="${REDIS_PASSWORD}" \
    dockerconfigjson="${DOCKERCONFIGJSON}"

elif command -v vault >/dev/null 2>&1 && vault token lookup >/dev/null 2>&1; then
  echo "Using local 'vault' CLI against ${VAULT_ADDR}..."
  vault kv put "${VAULT_PATH}" \
    access-token-salt="${ACCESS_TOKEN_SALT}" \
    jwt-secret-key="${JWT_SECRET_KEY}" \
    redis-password="${REDIS_PASSWORD}" \
    dockerconfigjson="${DOCKERCONFIGJSON}"

else
  echo ""
  echo "Neither 'oc' CLI nor 'vault' CLI is currently authenticated."
  echo "Please authenticate using one of the following:"
  echo ""
  echo "Option A: OpenShift CLI"
  echo "  oc login https://api.okd.claffey.cloud:6443"
  echo "  ./scripts/setup-vault-ghostfolio.sh"
  echo ""
  echo "Option B: Vault CLI"
  echo "  export VAULT_ADDR='https://vault.apps.okd.claffey.cloud'"
  echo "  vault login"
  echo "  ./scripts/setup-vault-ghostfolio.sh"
  exit 1
fi

echo ""
echo "Vault secrets for ghostfolio successfully configured!"
echo "ArgoCD / ExternalSecrets operator will now be able to resolve all keys."
