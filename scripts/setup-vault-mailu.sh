#!/usr/bin/env bash
# ==============================================================================
# Script: setup-vault-mailu.sh
# Purpose: Pre-populate HashiCorp Vault with Mailu secrets and Cloudflare API token
# Vault Paths:
#   - secret/mailu/config
#   - secret/mailu/relay
#   - secret/mailu/cloudflare
# ==============================================================================

set -euo pipefail

# External Vault URL for local vault CLI
export VAULT_ADDR="${VAULT_ADDR:-https://vault.apps.okd.claffey.cloud}"

CONFIG_PATH="secret/mailu/config"
RELAY_PATH="secret/mailu/relay"
CF_PATH="secret/mailu/cloudflare"

echo "=================================================================="
echo "               Mailu Vault Secrets Setup Helper                   "
echo "=================================================================="
echo "Target Paths:"
echo "  - Config Secrets : ${CONFIG_PATH}"
echo "  - Relay Secrets  : ${RELAY_PATH}"
echo "  - Cloudflare Token: ${CF_PATH}"
echo "------------------------------------------------------------------"

# Function to generate a secure random string
generate_secret() {
  local length="${1:-32}"
  if command -v openssl >/dev/null 2>&1; then
    openssl rand -hex "$((length / 2))"
  else
    tr -dc 'a-zA-Z0-9' </dev/urandom | head -c "${length}"
  fi
}

# 1. Config Secrets
SECRET_KEY="${SECRET_KEY:-}"
if [[ -z "${SECRET_KEY}" ]]; then
  GENERATED_KEY=$(generate_secret 32)
  read -rp "Enter Mailu Secret Key (press Enter for auto-generated): " INPUT_KEY
  SECRET_KEY="${INPUT_KEY:-${GENERATED_KEY}}"
fi

INITIAL_ADMIN_PW="${INITIAL_ADMIN_PW:-}"
if [[ -z "${INITIAL_ADMIN_PW}" ]]; then
  GENERATED_ADMIN_PW=$(generate_secret 24)
  read -rsp "Enter Initial Admin Password (press Enter for auto-generated): " INPUT_ADMIN_PW
  echo ""
  INITIAL_ADMIN_PW="${INPUT_ADMIN_PW:-${GENERATED_ADMIN_PW}}"
fi

DB_PW="${DB_PW:-}"
if [[ -z "${DB_PW}" ]]; then
  GENERATED_DB_PW=$(generate_secret 24)
  read -rsp "Enter Database Password (press Enter for auto-generated): " INPUT_DB_PW
  echo ""
  DB_PW="${INPUT_DB_PW:-${GENERATED_DB_PW}}"
fi

# 2. Relay Secrets (SMTP2GO default)
RELAYHOST="${RELAYHOST:-}"
if [[ -z "${RELAYHOST}" ]]; then
  read -rp "Enter Outbound Relay Host (press Enter for [mail.smtp2go.com]:587): " INPUT_RELAYHOST
  RELAYHOST="${INPUT_RELAYHOST:-[mail.smtp2go.com]:587}"
fi

RELAYUSER="${RELAYUSER:-}"
if [[ -z "${RELAYUSER}" ]]; then
  read -rp "Enter Outbound Relay Username (SMTP2GO SMTP user) [optional]: " RELAYUSER
fi

RELAYPASSWORD="${RELAYPASSWORD:-}"
if [[ -z "${RELAYPASSWORD}" ]]; then
  read -rsp "Enter Outbound Relay Password (SMTP2GO SMTP password) [optional]: " RELAYPASSWORD
  echo ""
fi

# 3. Dedicated Least-Privilege Cloudflare API Token (5 Mailu zones only)
CF_API_TOKEN="${CF_API_TOKEN:-}"
if [[ -z "${CF_API_TOKEN}" ]]; then
  read -rsp "Enter Dedicated Mailu Cloudflare API Token (5 zones DNS:Edit + Zone:Read) [optional]: " CF_API_TOKEN
  echo ""
fi

echo "------------------------------------------------------------------"
echo "Writing secrets to Vault..."

write_to_vault() {
  local token="${1}"
  local exec_cmd="${2}" # "oc" or "vault"

  if [[ "${exec_cmd}" = "oc" ]]; then
    echo "Writing Mailu config secrets via 'oc exec'..."
    oc exec -i -n vault vault-0 -c vault -- env VAULT_ADDR="http://127.0.0.1:8200" VAULT_TOKEN="${token}" vault kv put "${CONFIG_PATH}" \
      "SECRET_KEY=${SECRET_KEY}" \
      "INITIAL_ADMIN_PW=${INITIAL_ADMIN_PW}" \
      "DB_PW=${DB_PW}"

    echo "Writing Mailu relay secrets via 'oc exec'..."
    oc exec -i -n vault vault-0 -c vault -- env VAULT_ADDR="http://127.0.0.1:8200" VAULT_TOKEN="${token}" vault kv put "${RELAY_PATH}" \
      "RELAYHOST=${RELAYHOST}" \
      "RELAYUSER=${RELAYUSER}" \
      "RELAYPASSWORD=${RELAYPASSWORD}"

    if [[ -n "${CF_API_TOKEN}" ]]; then
      echo "Writing Cloudflare API token via 'oc exec'..."
      oc exec -i -n vault vault-0 -c vault -- env VAULT_ADDR="http://127.0.0.1:8200" VAULT_TOKEN="${token}" vault kv put "${CF_PATH}" \
        "api-token=${CF_API_TOKEN}"
    fi

  else
    echo "Writing Mailu config secrets via local vault CLI..."
    vault kv put "${CONFIG_PATH}" \
      "SECRET_KEY=${SECRET_KEY}" \
      "INITIAL_ADMIN_PW=${INITIAL_ADMIN_PW}" \
      "DB_PW=${DB_PW}"

    echo "Writing Mailu relay secrets via local vault CLI..."
    vault kv put "${RELAY_PATH}" \
      "RELAYHOST=${RELAYHOST}" \
      "RELAYUSER=${RELAYUSER}" \
      "RELAYPASSWORD=${RELAYPASSWORD}"

    if [[ -n "${CF_API_TOKEN}" ]]; then
      echo "Writing Cloudflare API token via local vault CLI..."
      vault kv put "${CF_PATH}" \
        "api-token=${CF_API_TOKEN}"
    fi
  fi
}

# Method 1: Fallback to oc exec if cluster-authenticated
if command -v oc >/dev/null 2>&1 && oc whoami >/dev/null 2>&1; then
  echo "Using 'oc exec' into Vault pod (vault-0)..."

  VAULT_TOKEN="${VAULT_TOKEN:-}"
  if [[ -z "${VAULT_TOKEN}" ]]; then
    VAULT_TOKEN=$(oc get secret -n vault vault-unseal-keys -o jsonpath='{.data.ROOT_TOKEN}' 2>/dev/null | base64 -d 2>/dev/null | tr -d '\r\n' || true)
  fi
  if [[ -z "${VAULT_TOKEN}" ]]; then
    VAULT_TOKEN=$(oc get secret -n vault vault-unseal-keys -o jsonpath='{.data.VAULT_DEV_ROOT_TOKEN_ID}' 2>/dev/null | base64 -d 2>/dev/null | tr -d '\r\n' || true)
  fi
  if [[ -z "${VAULT_TOKEN}" ]]; then
    VAULT_TOKEN=$(oc get secret -n vault vault-unseal-keys -o jsonpath='{.data.vault-root-token}' 2>/dev/null | base64 -d 2>/dev/null | tr -d '\r\n' || true)
  fi

  if [[ -n "${VAULT_TOKEN}" ]]; then
    write_to_vault "${VAULT_TOKEN}" "oc"
  else
    read -rsp "Enter Vault Token (or Root Token): " VAULT_TOKEN
    echo ""
    write_to_vault "${VAULT_TOKEN}" "oc"
  fi

# Method 2: Use vault CLI if logged in locally
elif command -v vault >/dev/null 2>&1 && vault token lookup >/dev/null 2>&1; then
  echo "Using local 'vault' CLI against ${VAULT_ADDR}..."
  write_to_vault "" "vault"

# Method 3: Instruct user how to authenticate
else
  echo ""
  echo "⚠️  Neither 'oc' CLI nor 'vault' CLI is currently authenticated."
  echo "Please authenticate using one of the following:"
  echo ""
  echo "Option A: OpenShift CLI"
  echo "  oc login https://api.okd.claffey.cloud:6443"
  echo "  ./scripts/setup-vault-mailu.sh"
  echo ""
  echo "Option B: Vault CLI"
  echo "  export VAULT_ADDR='https://vault.apps.okd.claffey.cloud'"
  echo "  vault login"
  echo "  ./scripts/setup-vault-mailu.sh"
  exit 1
fi

echo ""
echo "✅ Vault secrets for Mailu successfully configured!"
echo "ExternalSecrets operator will now sync these secrets to the 'mailu' namespace."
