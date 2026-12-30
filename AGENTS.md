# AGENTS.md — Instructions for AI Coding Agents

This file contains mandatory rules for any AI agent (Copilot, Claude, Cursor, Gemini, etc.)
working in this repository. Read it before making any changes.

---

## 🔐 SECRETS — NEVER COMMIT REAL VALUES

**This is a homelab GitOps repo synced to GitHub (public or private). Real secrets in git
history are a permanent leak risk. Follow these rules without exception.**

### Rules

1. **Never commit real API keys, passwords, tokens, or private keys.** Not in any file,
   not in any commit, not "just temporarily."

2. **Use `REPLACE_ME` as the placeholder value** for any secret field in YAML/config files
   that get committed. Add a comment explaining how to apply the real value.

   ```yaml
   # BAD — never do this:
   apiKey: "3-xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"

   # GOOD — do this:
   apiKey: "REPLACE_ME" # Apply with: oc create secret generic ... --from-literal=apiKey=<value>
   ```

3. **Secrets live on the cluster only.** Apply them with `oc apply` or `kubectl apply`
   directly. Do not round-trip them through git.

4. **Never read a secret off the cluster and then write it into a file that will be committed.**
   If you need to look up a secret to understand the schema, fine — but the value goes
   nowhere near the working tree.

5. **kubeconfig files are banned from git.** The `.gitignore` blocks `kubeconfig*` already.
   Never add a `-f` ignore flag to force-add one.

6. **Run gitleaks before committing** if you have added any credential-shaped strings:

   ```bash
   gitleaks protect --staged --config .gitleaks.toml
   ```

   The pre-commit hook does this automatically, but if you're applying commits in bulk,
   run it manually first.

7. **If you accidentally commit a secret**, stop and do the following before pushing:
   - Rewrite history with `git-filter-repo --replace-text`
   - Remove the file with `git-filter-repo --path <file> --invert-paths`
   - Force-push: `git push --force`
   - Rotate the credential immediately even if the repo is private

---

## 📁 Repo Layout

```text
kubernetes/          GitOps manifests — Kustomize bases + overlays
  argocd/            ArgoCD Application CRs and app-of-apps kustomizations
  truenas-csi/       Official TrueNAS CSI driver (democratic-csi fork)
  tns-csi/           tns-csi driver (WebSocket-native, side-by-side test)
  velero/            Backup with MinIO backend
  monitoring/        Prometheus + Grafana stack
  ...
okd-cluster/         OKD cluster install docs (NO kubeconfig files here)
```

## 🛠️ Workflow Conventions

- **ArgoCD is the source of truth.** Make changes in git, let ArgoCD sync. Don't `oc apply`
  manifests directly unless bootstrapping or debugging — and if you do, reconcile back to git.

- **Kustomize over raw YAML.** All app manifests use a `kustomization.yaml`. Add new
  resources to the `resources:` list; don't drop bare YAML files without a kustomization.

- **OCI Helm charts in ArgoCD** require `targetRevision` to be an exact semver string
  (e.g., `"0.17.6"`), not `HEAD`. Verify the version exists before committing:

  ```bash
  oc run helm-check --rm --restart=Never -it --image=alpine/helm:3 \
    -- pull oci://registry-1.docker.io/<org>/<chart> --destination /tmp
  ```

- **StorageClasses default to `Immediate` binding** in this cluster. Don't set
  `volumeBindingMode: WaitForFirstConsumer` unless you've verified the CSI driver
  supports topology awareness on OKD.

- **`oc` not `kubectl`** — the cluster is OKD (OpenShift). Most things work with either
  but SCCs, Routes, and ImageStreams need `oc`.

## ⚠️ Known Gotchas

| Area            | Gotcha                                                                                   |
| --------------- | ---------------------------------------------------------------------------------------- |
| `truenas-csi`   | Must use `--mode=controller` / `--mode=node` explicit flags or nodes deadlock on upgrade |
| Image Registry  | Uses MinIO S3 backend (`minio.claffey.cloud:9000`) with trusted CA bundle                |
| ArgoCD OCI Helm | Register OCI repo via a `Secret` with `enableOCI: "true"` in the `argocd` namespace      |
| TrueNAS API     | REST API is being removed in TrueNAS 26 — prefer WebSocket-based drivers (`tns-csi`)     |
| OKD upgrades    | CVO stalls if Image Registry is `Degraded` — always check registry health post-upgrade   |

---

## 🧪 CI & Kubernetes JSON Schema Validation (`k8s-gitops-ci`)

Both local GitLab (`.gitlab-ci.yml`) and GitHub Actions (`.github/workflows/gitops-ci.yml`) run `k8s-gitops-ci` against every MR/PR and push to `main`.

- **Rendered and raw Kubeconform checks are blocking** (since `v0.66.7`). Every CRD used in `kubernetes/` must have a matching JSON schema embedded in the `k8s-gitops-ci` image.
- **Schema catalog repo:** `/home/rclaffey/sync/kubernetes-json-schema` (`origin`: `killerclaffey/kubernetes-json-schema`, `homelab`: `rclaffey/kubernetes-json-schema`, `upstream`: `ArthurVardevanyan/kubernetes-json-schema`).
- **Pre-push local validation:**

  ```bash
  podman run --rm --userns=keep-id --security-opt label=disable -e HOME=/tmp \
    --entrypoint sh -v "$PWD:/work:ro" -w /work \
    ghcr.io/killerclaffey/arty-k8s-gitops-ci:main \
    -c 'git config --global --add safe.directory /work && k8s-gitops-ci test --assume-openshift --verbose'
  ```

### Adding a New CRD Schema (When CI Reports `could not find schema for <Kind>`)

1. **Extract the CRD schema** into `/home/rclaffey/sync/kubernetes-json-schema`:

   ```bash
   cd /home/rclaffey/sync/kubernetes-json-schema
   ./scripts/add-cluster-crds.sh                   # or pass specific CRD names
   git add custom-standalone-strict/
   git commit -m "chore(schemas): add <operator/crd> CRD schema"
   git push origin main && git push homelab main
   NEW_SHA="$(git rev-parse HEAD)"
   ```

2. **Pin the schema SHA and rebuild the CI image** (`killerclaffey/arty-k8s-gitops-ci`):

   ```bash
   gh variable set SCHEMA_REPO_SHA --repo killerclaffey/arty-k8s-gitops-ci --body "${NEW_SHA}"
   gh workflow run build-image.yml --repo killerclaffey/arty-k8s-gitops-ci --ref main
   ```

3. **Mirror the rebuilt multi-arch digest** to the local OKD GitLab registry:

   ```bash
   DIGEST="$(skopeo inspect --format '{{.Digest}}' docker://ghcr.io/killerclaffey/arty-k8s-gitops-ci:main)"
   skopeo copy --all --preserve-digests \
     "docker://ghcr.io/killerclaffey/arty-k8s-gitops-ci@${DIGEST}" \
     "docker://registry.apps.okd.claffey.cloud/rclaffey/homelab/k8s-gitops-ci:main"
   skopeo copy --all --preserve-digests \
     "docker://ghcr.io/killerclaffey/arty-k8s-gitops-ci@${DIGEST}" \
     "docker://registry.apps.okd.claffey.cloud/rclaffey/homelab/k8s-gitops-ci:latest"
   ```

4. **Bump the pinned `@sha256:...` digest** in `.gitlab-ci.yml` and `.github/workflows/gitops-ci.yml` (and in `ly-platform` / `homelab-network` if they consume the new CRD) and push to both `origin` and `github`.
