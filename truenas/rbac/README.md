# TrueNAS RBAC Reconciler

Declarative, idempotent TrueNAS 28 RBAC management for Kubernetes CSI service accounts.

See [docs/storage/truenas-csi-rbac.md](../../docs/storage/truenas-csi-rbac.md) for the full architecture, security rationale, and disaster recovery runbook.

## Files

- `spec.yaml` — Desired state for TrueNAS groups, privileges, users, API key metadata, and revoked key list (no secrets).
- `reconcile.py` — Idempotent Python 3 reconciler over SSH `midclt` (requires only Python 3, `PyYAML`, `ssh`, and `oc`).

## Common Operations

Check for drift (read-only; exits `0` if clean, `2` if drift detected):

```bash
python3 truenas/rbac/reconcile.py --diff
```

Apply groups, privileges, and users:

```bash
python3 truenas/rbac/reconcile.py --apply
```

Mint any missing declared API keys and write them in-memory to Kubernetes Secrets + Vault:

```bash
python3 truenas/rbac/reconcile.py --ensure-keys
```

Rotate a single driver's API key (updates Kubernetes Secret + Vault in memory, never prints key):

```bash
python3 truenas/rbac/reconcile.py --rotate-key tns-csi-driver
oc rollout restart deploy/tns-csi-driver-controller ds/tns-csi-driver-node -n tns-csi
```

Delete revoked legacy keys listed under `absent_keys`:

```bash
python3 truenas/rbac/reconcile.py --prune-keys
```
