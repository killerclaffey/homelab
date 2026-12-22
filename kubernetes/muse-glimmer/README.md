# Muse Glimmer 1.5 30B — local inference with scale-to-zero

Deploys an OpenAI-compatible `llama-server` for **Muse Glimmer 1.5 30B**
(`Muse-Glimmer-1.5-30B-INT4-Q4_K.gguf`, Vulkan/ROCm benchmark winner) on k84,
reusing the verified model cache in the `llm-bench-data` PVC.

## Architecture

```text
9router (namespace 9router)
  │  http://muse-glimmer.llm-bench.svc.cluster.local:8080/v1
  ▼
Service muse-glimmer  ──►  Deployment muse-glimmer-activator (always on, tiny)
                              │  scales via Kubernetes API (least-privilege Role)
                              ├──► Deployment muse-glimmer-server (0 ⇄ 1 replica)
                              │      llama-server + Vulkan, k84, 30G GTT, 16k ctx
                              └──► Service muse-glimmer-server (upstream proxy)
```

- **Scale to zero**: `muse-glimmer-server` is declared with `replicas: 0`.
  ArgoCD ignores `/spec/replicas` on that Deployment so the activator can scale
  it at runtime.
- **Wake on request**: the activator patches the scale subresource to 1, waits for
  readiness + `/health`, then streams/proxies the request (SSE-safe chunked proxy).
- **Idle scale down**: after `IDLE_TIMEOUT_SECONDS` (default 600s) with no in-flight
  requests, the activator scales the server back to 0.
- **Discovery does not wake**: `GET /v1/models` is answered statically by the
  activator, so 9Router/OpenCode periodic model refreshes don't spin up the GPU.
- **Streaming keepalive**: for `stream: true` requests the activator sends SSE
  `: keepalive` comments every 5s while the model wakes/prefills, so the
  OpenShift HAProxy route's 30s client timeout and 9Router don't drop slow
  first-token requests. The 9Router route/upstream timeouts are also raised
  (`haproxy.router.openshift.io/timeout: 10m`, `FETCH_CONNECT_TIMEOUT_MS=600000`).
- **Least privilege**: the activator ServiceAccount can only `get` the one
  Deployment and `get/patch/update` its scale subresource in `llm-bench`.
- **OKD**: PSA `restricted` namespace from `llm-bench`; non-root, dropped caps,
  RuntimeDefault seccomp, read-only rootfs, no SA token on the inference pod,
  pinned image digests, model PVC mounted read-only.

## 9Router

The `9router` Deployment gets an init container that idempotently seeds its SQLite
database with:

- custom OpenAI-compatible provider node `openai-compatible-chat-muse-glimmer`
  (prefix `muse-glimmer`, base URL `http://muse-glimmer.llm-bench.svc.cluster.local:8080/v1`)
- API-key connection `muse-glimmer-local` (placeholder local key; llama-server
  ignores it)
- custom model `muse-glimmer/muse-glimmer-1.5-30b` and convenient alias `muse-glimmer`

> Note: the prefix is `muse-glimmer`, not `muse`, because `muse` collides with
> a built-in 9router provider alias.

Client usage through 9Router:

```bash
curl http://9router.../v1/chat/completions \
  -H "Authorization: Bearer <9router-api-key>" \
  -H "Content-Type: application/json" \
  -d '{"model":"muse-glimmer/muse-glimmer-1.5-30b","messages":[{"role":"user","content":"Hello"}]}'
```

The first request after idle pauses while the model loads (~1–2 min on k84);
subsequent requests are served directly.

## Operations

```bash
# Inspect scale/wake state without waking the model
oc exec -n llm-bench deploy/muse-glimmer-activator -- \
  python3 -c 'import urllib.request;print(urllib.request.urlopen("http://127.0.0.1:8080/status").read().decode())'

# Force scale-down now (otherwise automatic after idle timeout)
oc scale -n llm-bench deployment/muse-glimmer-server --replicas=0
# Force scale-up (model is loaded once ready; idle reaper still applies)
oc scale -n llm-bench deployment/muse-glimmer-server --replicas=1
```

ArgoCD will not overwrite runtime replicas because the Application ignores
`/spec/replicas` for `muse-glimmer-server`.
