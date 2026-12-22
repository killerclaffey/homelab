#!/usr/bin/env python3
"""Scale-to-zero OpenAI-compatible activator for Muse Glimmer 1.5.

Receives requests on :8080, scales the llama-server Deployment from 0 -> 1
via the Kubernetes API, waits for readiness, proxies the request (including
SSE streaming), and scales back to 0 after an idle timeout.
"""

import json
import os
import signal
import ssl
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PORT = int(os.environ.get("PORT", "8080"))
UPSTREAM = os.environ.get("UPSTREAM", "http://muse-glimmer-server:8080").rstrip("/")
DEPLOYMENT_NAME = os.environ.get("DEPLOYMENT_NAME", "muse-glimmer-server")
IDLE_TIMEOUT = int(os.environ.get("IDLE_TIMEOUT_SECONDS", "600"))
SCALE_WAIT_TIMEOUT = int(os.environ.get("SCALE_WAIT_SECONDS", "300"))
SCALE_POLL_INTERVAL = float(os.environ.get("SCALE_POLL_SECONDS", "2"))
SA_DIR = Path("/var/run/secrets/kubernetes.io/serviceaccount")
API_SERVER = os.environ.get("KUBERNETES_API", "https://kubernetes.default.svc").rstrip("/")


def log(message):
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    print(f"[{stamp}] activator: {message}", flush=True)


def read_namespace():
    env_ns = os.environ.get("POD_NAMESPACE", "").strip()
    if env_ns:
        return env_ns
    return (SA_DIR / "namespace").read_text(encoding="utf-8").strip()


NAMESPACE = read_namespace()
TOKEN = (SA_DIR / "token").read_text(encoding="utf-8").strip()
SSL_CONTEXT = ssl.create_default_context(cafile=str(SA_DIR / "ca.crt"))

# Internal cluster traffic must never go through an outbound proxy.
OPENER = urllib.request.build_opener(
    urllib.request.ProxyHandler({}),
    urllib.request.HTTPSHandler(context=SSL_CONTEXT),
)

state_lock = threading.Lock()
wake_lock = threading.Lock()
state = {
    "in_flight": 0,
    "last_activity": time.monotonic(),
    "last_ready": 0.0,
}


def k8s_request(method, path, body=None, content_type="application/json"):
    headers = {
        "Authorization": f"Bearer {TOKEN}",
        "Accept": "application/json",
    }
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = content_type
    req = urllib.request.Request(API_SERVER + path, data=data, headers=headers, method=method)
    with OPENER.open(req, timeout=20) as resp:
        raw = resp.read()
    return json.loads(raw.decode("utf-8")) if raw else {}


def deployment_path():
    return f"/apis/apps/v1/namespaces/{NAMESPACE}/deployments/{DEPLOYMENT_NAME}"


def get_deployment():
    return k8s_request("GET", deployment_path())


def scale_deployment(replicas):
    path = f"{deployment_path()}/scale"
    for attempt in range(3):
        try:
            k8s_request(
                "PATCH",
                path,
                {"spec": {"replicas": int(replicas)}},
                content_type="application/merge-patch+json",
            )
            log(f"scaled {DEPLOYMENT_NAME} to {replicas}")
            return
        except Exception as exc:
            if attempt == 2:
                raise
            log(f"scale to {replicas} failed (attempt {attempt + 1}): {exc}")
            time.sleep(1)


def upstream_healthy():
    try:
        req = urllib.request.Request(f"{UPSTREAM}/health", method="GET")
        with OPENER.open(req, timeout=5) as resp:
            return resp.status == 200
    except Exception:
        return False


def deployment_state():
    dep = get_deployment()
    spec_replicas = (dep.get("spec") or {}).get("replicas", 0) or 0
    ready = (dep.get("status") or {}).get("readyReplicas", 0) or 0
    return spec_replicas, ready


def ensure_awake():
    with wake_lock:
        spec_replicas, ready = deployment_state()
        if spec_replicas >= 1 and ready >= 1 and upstream_healthy():
            return
        if spec_replicas < 1:
            log("request received while scaled to zero; scaling up")
            scale_deployment(1)
        deadline = time.monotonic() + SCALE_WAIT_TIMEOUT
        while time.monotonic() < deadline:
            time.sleep(SCALE_POLL_INTERVAL)
            try:
                spec_replicas, ready = deployment_state()
            except Exception as exc:
                log(f"deployment poll failed: {exc}")
                continue
            if spec_replicas >= 1 and ready >= 1 and upstream_healthy():
                log("model server is ready")
                return
        raise TimeoutError(
            f"Muse Glimmer did not become ready within {SCALE_WAIT_TIMEOUT}s "
            f"(deployment={DEPLOYMENT_NAME}, namespace={NAMESPACE})"
        )


def idle_reaper():
    while True:
        time.sleep(15)
        try:
            with wake_lock:
                with state_lock:
                    idle_for = time.monotonic() - state["last_activity"]
                    in_flight = state["in_flight"]
                if idle_for < IDLE_TIMEOUT or in_flight > 0:
                    continue
                spec_replicas, _ = deployment_state()
                if spec_replicas > 0:
                    log(f"idle for {int(idle_for)}s with no requests; scaling down")
                    scale_deployment(0)
                    with state_lock:
                        state["last_activity"] = time.monotonic()
        except Exception as exc:
            log(f"idle reaper error: {exc}")


HOP_BY_HOP = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        log(f"{self.command} {self.path} -> {fmt % args}")

    def send_json(self, status, payload):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path in ("/healthz", "/readyz"):
            self.send_json(200, {"status": "ok"})
            return
        if path == "/status":
            with state_lock:
                idle_for = time.monotonic() - state["last_activity"]
                in_flight = state["in_flight"]
            try:
                spec_replicas, ready = deployment_state()
            except Exception as exc:
                self.send_json(503, {"error": str(exc)})
                return
            self.send_json(
                200,
                {
                    "deployment": DEPLOYMENT_NAME,
                    "namespace": NAMESPACE,
                    "replicas": spec_replicas,
                    "ready_replicas": ready,
                    "in_flight": in_flight,
                    "idle_seconds": round(idle_for, 1),
                    "idle_timeout_seconds": IDLE_TIMEOUT,
                },
            )
            return
        # Model discovery must not wake an idle GPU model. 9router and OpenCode
        # refresh /v1/models periodically; the local llama-server only serves one
        # fixed model alias, so answer this statically.
        if path == "/v1/models":
            self.send_json(
                200,
                {
                    "object": "list",
                    "data": [
                        {
                            "id": os.environ.get("MODEL_ID", "muse-glimmer-1.5-30b"),
                            "object": "model",
                            "created": 0,
                            "owned_by": "local",
                        }
                    ],
                },
            )
            return
        self.handle_proxy()

    def do_POST(self):
        self.handle_proxy()

    def do_PUT(self):
        self.handle_proxy()

    def do_PATCH(self):
        self.handle_proxy()

    def do_DELETE(self):
        self.handle_proxy()

    def do_OPTIONS(self):
        self.handle_proxy()

    def read_body(self):
        length_header = self.headers.get("Content-Length")
        if length_header:
            length = int(length_header)
            return self.rfile.read(length) if length > 0 else None
        if (self.headers.get("Transfer-Encoding", "").lower() == "chunked"):
            chunks = []
            while True:
                line = self.rfile.readline().strip()
                if not line:
                    continue
                size = int(line.split(b";", 1)[0], 16)
                if size == 0:
                    self.rfile.readline()
                    break
                chunks.append(self.rfile.read(size))
                self.rfile.read(2)
            return b"".join(chunks)
        return None

    def is_streaming_request(self, body):
        if self.command != "POST" or not body:
            return False
        path = self.path.split("?", 1)[0]
        if not (
            path.endswith("/chat/completions")
            or path.endswith("/messages")
            or path.endswith("/completions")
        ):
            return False
        ctype = (self.headers.get("Content-Type") or "").lower()
        if "json" in ctype or not ctype:
            try:
                data = json.loads(body.decode("utf-8"))
                if isinstance(data, dict) and data.get("stream") is True:
                    return True
            except Exception:
                pass
        return "text/event-stream" in (self.headers.get("Accept") or "").lower()

    def upstream_headers(self):
        headers = {}
        for key, value in self.headers.items():
            lower = key.lower()
            if lower in HOP_BY_HOP or lower in ("host", "content-length"):
                continue
            headers[key] = value
        return headers

    def write_chunk(self, data):
        self.wfile.write(f"{len(data):X}\r\n".encode("ascii"))
        self.wfile.write(data)
        self.wfile.write(b"\r\n")
        self.wfile.flush()

    def end_chunked(self):
        try:
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()
        except Exception:
            pass

    def ensure_awake_with_keepalive(self):
        """Wake the model while sending SSE comments so upstream proxies
        (OpenShift HAProxy default 30s client timeout, 9router) don't drop the
        connection during model load / long prompt prefill."""
        outcome = {}

        def worker():
            try:
                ensure_awake()
                outcome["ok"] = True
            except Exception as exc:  # noqa: BLE001
                outcome["error"] = exc

        thread = threading.Thread(target=worker, daemon=True)
        thread.start()
        while thread.is_alive():
            thread.join(timeout=5.0)
            if thread.is_alive():
                try:
                    self.write_chunk(b": keepalive\n\n")
                except Exception:
                    self.close_connection = True
                    raise
        if "error" in outcome:
            raise outcome["error"]

    def handle_proxy(self):
        self._sse_started = False
        body = self.read_body()
        with state_lock:
            state["in_flight"] += 1
            state["last_activity"] = time.monotonic()
        try:
            if self.is_streaming_request(body):
                self.handle_streaming_proxy(body)
                return
            ensure_awake()
            self.proxy_request(body)
        except TimeoutError as exc:
            log(f"wake timeout: {exc}")
            if not self._sse_started:
                self.send_json(
                    503,
                    {
                        "error": {
                            "message": str(exc),
                            "type": "service_unavailable",
                        }
                    },
                )
        except Exception as exc:
            log(f"proxy error: {exc}")
            if not self._sse_started:
                try:
                    self.send_json(
                        502,
                        {"error": {"message": f"upstream proxy error: {exc}", "type": "bad_gateway"}},
                    )
                except Exception:
                    pass
        finally:
            with state_lock:
                state["in_flight"] -= 1
                state["last_activity"] = time.monotonic()

    def handle_streaming_proxy(self, body):
        self._sse_started = True
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-transform")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        try:
            self.ensure_awake_with_keepalive()
            self.stream_upstream_sse(body)
        except Exception as exc:
            log(f"streaming proxy error: {exc}")
            try:
                payload = json.dumps(
                    {"error": {"message": str(exc), "type": "upstream_error"}}
                ).encode("utf-8")
                self.write_chunk(b"data: " + payload + b"\n\n")
                self.write_chunk(b"data: [DONE]\n\n")
            except Exception:
                pass
        finally:
            self.end_chunked()

    def open_upstream_with_keepalive(self, body):
        """Open the upstream streaming request while emitting SSE keepalive
        comments; llama-server sends no response headers until prefill finishes."""
        outcome = {}

        def worker():
            try:
                url = UPSTREAM + self.path
                req = urllib.request.Request(
                    url, data=body, headers=self.upstream_headers(), method=self.command
                )
                try:
                    outcome["resp"] = OPENER.open(req, timeout=3600)
                except urllib.error.HTTPError as exc:
                    outcome["resp"] = exc
            except Exception as exc:  # noqa: BLE001
                outcome["error"] = exc

        thread = threading.Thread(target=worker, daemon=True)
        thread.start()
        while thread.is_alive():
            thread.join(timeout=5.0)
            if thread.is_alive():
                try:
                    self.write_chunk(b": keepalive\n\n")
                except Exception:
                    self.close_connection = True
                    raise
        if "error" in outcome:
            raise outcome["error"]
        return outcome["resp"]

    def stream_upstream_sse(self, body):
        resp = self.open_upstream_with_keepalive(body)
        try:
            status = resp.status
            if status != 200:
                detail = resp.read(4096).decode("utf-8", errors="replace")
                log(f"upstream returned {status}: {detail[:300]}")
                payload = json.dumps(
                    {
                        "error": {
                            "message": f"upstream returned {status}",
                            "type": "upstream_error",
                            "detail": detail[:1000],
                        }
                    }
                ).encode("utf-8")
                self.write_chunk(b"data: " + payload + b"\n\n")
                self.write_chunk(b"data: [DONE]\n\n")
                return
            reader = getattr(resp, "read1", None) or resp.read
            while True:
                chunk = reader(8192)
                if not chunk:
                    break
                self.write_chunk(chunk)
        finally:
            resp.close()

    def proxy_request(self, body):
        url = UPSTREAM + self.path
        headers = self.upstream_headers()
        req = urllib.request.Request(url, data=body, headers=headers, method=self.command)
        try:
            resp = OPENER.open(req, timeout=3600)
        except urllib.error.HTTPError as exc:
            resp = exc

        status = resp.status
        resp_headers = list(resp.headers.items())
        content_length = resp.headers.get("Content-Length")
        chunked = (
            content_length is None
            and self.command != "HEAD"
            and status not in (204, 304)
        )

        self.send_response(status)
        for key, value in resp_headers:
            lower = key.lower()
            if lower in HOP_BY_HOP:
                continue
            if lower == "content-length" and chunked:
                continue
            self.send_header(key, value)
        if chunked:
            self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()

        try:
            reader = getattr(resp, "read1", None) or resp.read
            while True:
                chunk = reader(4096)
                if not chunk:
                    break
                if chunked:
                    self.write_chunk(chunk)
                else:
                    self.wfile.write(chunk)
                    self.wfile.flush()
            if chunked:
                self.end_chunked()
        finally:
            resp.close()


def main():
    log(
        f"starting namespace={NAMESPACE} deployment={DEPLOYMENT_NAME} "
        f"upstream={UPSTREAM} idle_timeout={IDLE_TIMEOUT}s"
    )
    reaper = threading.Thread(target=idle_reaper, daemon=True)
    reaper.start()
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    server.daemon_threads = True

    def stop(signum, _frame):
        log(f"received signal {signum}; shutting down")
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        server.serve_forever()
    finally:
        server.server_close()
        log("stopped")


if __name__ == "__main__":
    main()
