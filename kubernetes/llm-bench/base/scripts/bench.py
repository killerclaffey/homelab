#!/usr/bin/env python3
"""Benchmark runner for the llm-bench ArgoCD application.

Runs inside the llama.cpp container on an OKD node. Downloads pinned,
checksum-verified official GGUF files to a PVC, runs llama-bench for the
requested backends, and writes raw results to the PVC.
"""

import hashlib
import json
import os
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

DATA_DIR = Path("/data")
MODELS_DIR = DATA_DIR / "models"
RESULTS_DIR = DATA_DIR / "results"
RAW_DIR = RESULTS_DIR / "raw"
LOG_DIR = RESULTS_DIR / "logs"
RUNS_DIR = RESULTS_DIR / "runs"
SCRIPTS_DIR = Path("/scripts")
MODELS_JSON = SCRIPTS_DIR / "models.json"
INDEX_FILE = RESULTS_DIR / "results-index.jsonl"
ERRORS_FILE = RESULTS_DIR / "errors.jsonl"

NODE = os.environ.get("BENCH_NODE", "").strip()
BACKENDS = [
    b.strip().lower()
    for b in os.environ.get("BENCH_BACKENDS", "").split(",")
    if b.strip()
]
RUN_SERVER = os.environ.get("BENCH_SERVER", "0") == "1"
MODEL_IDS = [
    x.strip()
    for x in os.environ.get("BENCH_MODEL_IDS", "").split(",")
    if x.strip()
]
CPU_THREADS = os.environ.get("BENCH_CPU_THREADS", "16")
HSA_OVERRIDE = os.environ.get("HSA_OVERRIDE_GFX_VERSION", "11.0.0")


def log(message):
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    print(f"[{stamp}] {message}", flush=True)


def fmtd(value, digits=3):
    return "n/a" if value is None else f"{value:.{digits}f}"


def append_jsonl(path, record):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, sort_keys=True) + "\n")


def sha256_file(path):
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def run_logged(cmd, log_path, timeout_s, env=None, cwd="/app"):
    """Run a command, tee combined output into log_path and stdout."""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log(f"RUN: {' '.join(cmd)}")
    with log_path.open("w", encoding="utf-8", errors="replace") as log_fh:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
            bufsize=1,
            cwd=cwd,
            env=env,
            start_new_session=True,
        )

        def pump():
            assert proc.stdout is not None
            for line in iter(proc.stdout.readline, ""):
                log_fh.write(line)
                log_fh.flush()
                sys.stdout.write(line)
                sys.stdout.flush()
            proc.stdout.close()

        reader = threading.Thread(target=pump, daemon=True)
        reader.start()
        try:
            returncode = proc.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            log(f"TIMEOUT after {timeout_s}s: {' '.join(cmd)}")
            try:
                os.killpg(proc.pid, signal.SIGTERM)
                proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                proc.wait()
            except ProcessLookupError:
                pass
            returncode = 124
        reader.join(timeout=10)
    return returncode


def ensure_pvc_layout():
    for path in (MODELS_DIR, RAW_DIR, LOG_DIR, RUNS_DIR):
        path.mkdir(parents=True, exist_ok=True)
    probe = RESULTS_DIR / ".write-test"
    probe.write_text("ok", encoding="utf-8")
    probe.unlink()


def verify_file(path, expected_size, expected_sha):
    if not path.exists():
        return False
    if path.stat().st_size != expected_size:
        return False
    digest = sha256_file(path)
    if digest != expected_sha:
        log(f"CHECKSUM MISMATCH: {path} got={digest} want={expected_sha}")
        return False
    return True


def hf_url(model, filename):
    repo = model["source_repo"]
    revision = model["revision"]
    encoded = urllib.parse.quote(filename)
    return f"https://huggingface.co/{repo}/resolve/{revision}/{encoded}"


def model_dir(model):
    return MODELS_DIR / model["id"]


def model_ready(model):
    directory = model_dir(model)
    marker = directory / ".verified"
    if not marker.exists():
        return False
    try:
        verified = json.loads(marker.read_text(encoding="utf-8"))
    except Exception:
        return False
    if verified.get("revision") != model["revision"]:
        return False
    for f in model["files"]:
        p = directory / f["name"]
        if not p.exists() or p.stat().st_size != f["size"]:
            return False
    return True


def download_model(model):
    directory = model_dir(model)
    directory.mkdir(parents=True, exist_ok=True)
    marker = directory / ".verified"

    if model_ready(model):
        log(f"MODEL CACHED: {model['id']}")
        return True

    for f in model["files"]:
        dest = directory / f["name"]
        part = directory / (f["name"] + ".part")
        url = hf_url(model, f["name"])
        expected_size = int(f["size"])
        expected_sha = f["sha256"]

        if verify_file(dest, expected_size, expected_sha):
            log(f"VERIFIED: {dest.name}")
            continue
        if dest.exists():
            log(f"Removing invalid cached file: {dest}")
            dest.unlink()

        if part.exists():
            part_size = part.stat().st_size
            if part_size == expected_size:
                if verify_file(part, expected_size, expected_sha):
                    os.replace(part, dest)
                    log(f"VERIFIED RESUMED FILE: {dest.name}")
                    continue
                log(f"Removing corrupt partial file: {part}")
                part.unlink()
            elif part_size > expected_size:
                log(f"Removing oversized partial file: {part}")
                part.unlink()
            else:
                log(f"Resuming {part.name} from {part_size} bytes")

        log(
            f"DOWNLOAD: {model['id']}/{f['name']} "
            f"({expected_size / 1073741824:.2f} GiB) from {model['source_repo']}"
        )
        cmd = [
            "curl",
            "--fail",
            "--location",
            "--retry",
            "8",
            "--retry-all-errors",
            "--retry-delay",
            "5",
            "--connect-timeout",
            "30",
            "--continue-at",
            "-",
            "--output",
            str(part),
            url,
        ]
        rc = run_logged(
            cmd,
            LOG_DIR / f"download_{model['id']}_{f['name']}.log",
            timeout_s=14400,
            cwd=str(directory),
        )
        if rc != 0:
            raise RuntimeError(f"curl failed rc={rc} for {url}")
        if not part.exists():
            raise RuntimeError(f"downloaded file missing: {part}")
        if part.stat().st_size != expected_size:
            raise RuntimeError(
                f"size mismatch for {part}: got={part.stat().st_size} want={expected_size}"
            )
        log(f"VERIFYING: {dest.name}")
        if not verify_file(part, expected_size, expected_sha):
            bad = directory / (f["name"] + ".bad")
            if bad.exists():
                bad.unlink()
            os.replace(part, bad)
            raise RuntimeError(f"checksum mismatch for {f['name']}")
        os.replace(part, dest)
        log(f"VERIFIED: {dest.name}")

    marker.write_text(
        json.dumps(
            {
                "id": model["id"],
                "revision": model["revision"],
                "source_repo": model["source_repo"],
                "files": [f["name"] for f in model["files"]],
                "verified_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    return True


def check_devices(backend):
    if backend == "rocm":
        missing = [p for p in ("/dev/kfd", "/dev/dri/renderD128") if not Path(p).exists()]
        if missing:
            raise RuntimeError(f"ROCm device nodes missing: {missing}")
    elif backend == "vulkan":
        dri = sorted(str(p) for p in Path("/dev/dri").glob("renderD*")) if Path("/dev/dri").exists() else []
        if not dri:
            raise RuntimeError("Vulkan render device nodes missing under /dev/dri")
        log(f"Vulkan render nodes: {dri}")
    else:
        return

    icds = sorted(str(p) for p in Path("/usr/share/vulkan/icd.d").glob("*radeon*.json")) if Path("/usr/share/vulkan/icd.d").exists() else []
    if icds:
        log(f"RADV Vulkan ICDs available: {icds}")


def base_env():
    env = os.environ.copy()
    env.setdefault("HOME", "/tmp")
    env.setdefault("TMPDIR", "/tmp")
    env["PYTHONUNBUFFERED"] = "1"
    env["HSA_OVERRIDE_GFX_VERSION"] = HSA_OVERRIDE
    if NODE:
        env["BENCH_NODE"] = NODE
    return env


def bench_command(model, backend, prompt, gen, reps):
    main_file = model_dir(model) / model["main_file"]
    cmd = [
        "/app/llama-bench",
        "-m",
        str(main_file),
        "-p",
        str(prompt),
        "-n",
        str(gen),
        "-r",
        str(reps),
        "-o",
        "md",
    ]
    if backend in ("rocm", "vulkan"):
        cmd.extend(["-ngl", "999"])
    elif backend == "cpu":
        cmd.extend(["-ngl", "0", "-t", str(CPU_THREADS)])
    else:
        raise ValueError(f"unknown backend {backend}")
    return cmd


def smoke_test(model, backend):
    check_devices(backend)
    raw_path = RAW_DIR / f"smoke_{NODE}_{backend}.md"
    log_path = LOG_DIR / f"smoke_{NODE}_{backend}.log"
    cmd = bench_command(model, backend, prompt=64, gen=16, reps=1)
    rc = run_logged(cmd, log_path, timeout_s=600, env=base_env())
    if rc == 0:
        # Keep the raw markdown output separate: llama-bench writes it to stdout,
        # which is captured in the log; copy it into the md path for parsers.
        raw_path.write_text(log_path.read_text(encoding="utf-8", errors="replace"), encoding="utf-8")
    return rc


def run_bench(model, backend, prompt, gen, reps, timeout_s=3600):
    label = f"p{prompt}_n{gen}"
    raw_path = RAW_DIR / f"{NODE}_{backend}_{model['id']}_{label}.md"
    log_path = LOG_DIR / f"{NODE}_{backend}_{model['id']}_{label}.log"
    cmd = bench_command(model, backend, prompt, gen, reps)
    rc = run_logged(cmd, log_path, timeout_s=timeout_s, env=base_env())
    if raw_path.exists():
        raw_path.unlink()
    raw_path.write_text(log_path.read_text(encoding="utf-8", errors="replace"), encoding="utf-8")
    record = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "node": NODE,
        "model_id": model["id"],
        "backend": backend,
        "benchmark": label,
        "prompt": prompt,
        "gen": gen,
        "reps": reps,
        "exit": rc,
        "raw_file": str(raw_path.relative_to(DATA_DIR)),
        "log_file": str(log_path.relative_to(DATA_DIR)),
    }
    append_jsonl(INDEX_FILE, record)
    if rc != 0:
        append_jsonl(
            ERRORS_FILE,
            {
                "ts": record["ts"],
                "node": NODE,
                "model_id": model["id"],
                "backend": backend,
                "benchmark": label,
                "exit": rc,
                "error": f"llama-bench exited {rc}",
                "log_file": record["log_file"],
            },
        )
    return rc


def server_test(model):
    main_file = model_dir(model) / model["main_file"]
    port = 18080
    log_path = LOG_DIR / f"server_{NODE}_{model['id']}.log"
    result_path = RAW_DIR / f"server_{NODE}_{model['id']}.json"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log(f"SERVER TEST: {model['id']} on port {port}")
    env = base_env()
    cmd = [
        "/app/llama-server",
        "-m",
        str(main_file),
        "-ngl",
        "999",
        "-c",
        "4096",
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
        "--jinja",
    ]
    with log_path.open("w", encoding="utf-8", errors="replace") as log_fh:
        proc = subprocess.Popen(
            cmd,
            stdout=log_fh,
            stderr=subprocess.STDOUT,
            text=True,
            cwd="/app",
            env=env,
            start_new_session=True,
        )
        try:
            health_url = f"http://127.0.0.1:{port}/health"
            deadline = time.monotonic() + 600
            healthy = False
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    raise RuntimeError(f"llama-server exited early rc={proc.returncode}")
                try:
                    with urllib.request.urlopen(health_url, timeout=5) as resp:
                        if resp.status == 200:
                            healthy = True
                            break
                except Exception:
                    time.sleep(2)
            if not healthy:
                raise RuntimeError("llama-server health timeout")

            body = {
                "model": "benchmark",
                "messages": [
                    {
                        "role": "user",
                        "content": "Write a concise paragraph explaining what a homelab is.",
                    }
                ],
                "max_tokens": 128,
                "temperature": 0.2,
                "stream": True,
                "stream_options": {"include_usage": True},
            }
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/v1/chat/completions",
                data=json.dumps(body).encode("utf-8"),
                headers={"Content-Type": "application/json"},
            )
            t0 = time.monotonic()
            first_token = None
            last_token = None
            chunks = []
            usage = None
            with urllib.request.urlopen(req, timeout=900) as resp:
                for raw_line in resp:
                    line = raw_line.decode("utf-8", errors="replace").strip()
                    if not line.startswith("data: "):
                        continue
                    payload = line[6:].strip()
                    if payload == "[DONE]":
                        break
                    try:
                        obj = json.loads(payload)
                    except json.JSONDecodeError:
                        continue
                    now = time.monotonic()
                    if obj.get("usage"):
                        usage = obj["usage"]
                    for choice in obj.get("choices") or []:
                        delta = choice.get("delta") or {}
                        content = (
                            delta.get("content")
                            or delta.get("reasoning_content")
                            or delta.get("reasoning")
                        )
                        if content:
                            if first_token is None:
                                first_token = now
                            last_token = now
                            chunks.append(content)
            end = time.monotonic()
            total_s = (last_token or end) - t0
            ttft_s = (first_token - t0) if first_token is not None else None
            completion_tokens = (usage or {}).get("completion_tokens") or len(chunks)
            decode_s = (
                (last_token - first_token)
                if first_token is not None and last_token is not None and last_token > first_token
                else total_s
            )
            result = {
                "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "node": NODE,
                "model_id": model["id"],
                "backend": "rocm",
                "ttft_s": ttft_s,
                "total_s": total_s,
                "completion_tokens": completion_tokens,
                "stream_chunks": len(chunks),
                "tokens_per_s_total": (completion_tokens / total_s) if total_s > 0 else None,
                "tokens_per_s_decode": (
                    (completion_tokens - 1) / decode_s
                    if decode_s > 0 and completion_tokens > 1
                    else None
                ),
                "usage": usage,
                "output_preview": "".join(chunks)[:400],
                "log_file": str(log_path.relative_to(DATA_DIR)),
            }
            result_path.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
            log(
                f"SERVER RESULT: {model['id']} ttft={fmtd(ttft_s)}s "
                f"tok/s_total={fmtd(result['tokens_per_s_total'], 2)} "
                f"tokens={completion_tokens}"
            )
            return True
        finally:
            if proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                    proc.wait(timeout=15)
                except Exception:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    proc.wait()


def main():
    if not NODE:
        raise RuntimeError("BENCH_NODE is required")
    if not BACKENDS:
        raise RuntimeError("BENCH_BACKENDS is required")
    log(f"Starting llm-bench on node={NODE} backends={BACKENDS} server={RUN_SERVER}")
    ensure_pvc_layout()
    models = json.loads(MODELS_JSON.read_text(encoding="utf-8"))
    selected = [
        m
        for m in models
        if m.get("node") == NODE and (not MODEL_IDS or m["id"] in MODEL_IDS)
    ]
    if not selected:
        raise RuntimeError(f"No models configured for node {NODE} (filter={MODEL_IDS})")

    # Smallest first: gives a cheap smoke test and early results while large
    # models download/run later.
    selected.sort(key=lambda m: sum(int(f["size"]) for f in m["files"]))

    # Smoke-test each requested backend before spending time on the matrix.
    first = selected[0]
    download_model(first)
    for backend in BACKENDS:
        rc = smoke_test(first, backend)
        if rc != 0:
            raise RuntimeError(f"smoke test failed for backend={backend} rc={rc}")
        log(f"SMOKE OK: backend={backend} model={first['id']}")

    for model in selected:
        log(f"=== MODEL: {model['id']} ({model['display']}) ===")
        download_model(model)
        for backend in BACKENDS:
            rc = run_bench(model, backend, prompt=512, gen=128, reps=3 if backend != "cpu" else 1, timeout_s=3600)
            log(f"BENCH DONE: {model['id']} backend={backend} rc={rc}")
            if rc == 0 and backend in ("rocm", "vulkan") and model.get("long_context"):
                rc_long = run_bench(model, backend, prompt=2048, gen=128, reps=1, timeout_s=3600)
                log(f"LONG CONTEXT DONE: {model['id']} backend={backend} rc={rc_long}")
            if rc == 0 and backend == "rocm" and RUN_SERVER and model.get("server_test"):
                try:
                    server_test(model)
                except Exception as exc:
                    log(f"SERVER TEST FAILED: {model['id']}: {exc}")
                    append_jsonl(
                        ERRORS_FILE,
                        {
                            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                            "node": NODE,
                            "model_id": model["id"],
                            "backend": "rocm",
                            "benchmark": "server",
                            "error": str(exc),
                        },
                    )

    log("ALL DONE")


if __name__ == "__main__":
    main()
