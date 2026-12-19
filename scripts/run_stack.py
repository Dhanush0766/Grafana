"""Start the local OTel collector + the demo app, wired to Grafana Cloud.

    python scripts/run_stack.py            # app -> local collector (PII + tail sampling) -> Grafana Cloud
    python scripts/run_stack.py --direct   # app -> Grafana Cloud OTLP gateway (no tail sampling)
    python scripts/run_stack.py --before   # starter retrieval (no hybrid rerank) to show the bug

Reads credentials from ./.env (GRAFANA_INSTANCE_ID, GRAFANA_CLOUD_TOKEN,
OTEL_EXPORTER_OTLP_ENDPOINT). Ctrl+C stops both processes.
"""

from __future__ import annotations

import argparse
import base64
import os
import pathlib
import subprocess
import sys
import time
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
from grafana_api import load_env  # noqa: E402

COLLECTOR = ROOT / ".tools" / "otelcol" / (
    "otelcol-contrib.exe" if os.name == "nt" else "otelcol-contrib"
)


def wait_http(url: str, timeout: float = 30) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            urllib.request.urlopen(url, timeout=2)
            return True
        except Exception:
            time.sleep(0.5)
    return False


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--direct", action="store_true", help="skip the local collector")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--before", action="store_true",
                        help="disable the hybrid-rerank fix (reproduces off-topic answers)")
    args = parser.parse_args()

    load_env()
    procs: list[subprocess.Popen] = []
    app_env = dict(os.environ)
    app_env.setdefault("LLM_MODE", "mock")
    app_env["RAG_HYBRID_RERANK"] = "false" if args.before else app_env.get("RAG_HYBRID_RERANK", "true")

    if not args.direct:
        if not COLLECTOR.exists():
            sys.exit(f"collector binary not found at {COLLECTOR} (see README: Grafana Cloud setup)")
        auth = base64.b64encode(
            f"{os.environ['GRAFANA_INSTANCE_ID']}:{os.environ['GRAFANA_CLOUD_TOKEN']}".encode()
        ).decode()
        col_env = {
            **os.environ,
            "GRAFANA_OTLP_ENDPOINT": os.environ["OTEL_EXPORTER_OTLP_ENDPOINT"],
            "GRAFANA_OTLP_AUTH": auth,
        }
        print("starting otelcol-contrib (PII transform + tail_sampling) ...")
        procs.append(
            subprocess.Popen(
                [str(COLLECTOR), "--config", str(ROOT / "collector" / "otelcol-cloud.yaml")],
                env=col_env,
                stdout=open(ROOT / ".tools" / "collector.log", "w"),
                stderr=subprocess.STDOUT,
            )
        )
        if not wait_http("http://127.0.0.1:13133/"):
            print("collector failed to start; see .tools/collector.log")
            procs[0].terminate()
            sys.exit(1)
        # App talks to the local collector; credentials stay in the collector.
        app_env["OTEL_EXPORTER_OTLP_ENDPOINT"] = "http://127.0.0.1:4318"
        app_env.pop("OTEL_EXPORTER_OTLP_HEADERS", None)

    # Use the project venv created by `uv sync` (falls back to this interpreter).
    venv_py = ROOT / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    python = str(venv_py) if venv_py.exists() else sys.executable
    print(f"starting demo app on http://127.0.0.1:{args.port} ...")
    procs.append(
        subprocess.Popen(
            [
                python, "-m", "uvicorn", "demo.server:app",
                "--app-dir", "demo", "--host", "127.0.0.1", "--port", str(args.port),
            ],
            cwd=ROOT,
            env=app_env,
        )
    )
    try:
        while all(p.poll() is None for p in procs):
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        for p in procs:
            p.terminate()
        for p in procs:
            try:
                p.wait(timeout=10)
            except subprocess.TimeoutExpired:
                p.kill()


if __name__ == "__main__":
    main()
