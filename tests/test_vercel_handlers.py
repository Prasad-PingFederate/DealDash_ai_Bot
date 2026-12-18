"""Tests for Vercel entrypoints in root (`dealdashboatai`) and `dealbot/` (`dealbot`)."""
import http.server
import json
import os
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path

from dealbot import main as dealbot_main


REPO_ROOT = Path(__file__).resolve().parent.parent


def _http_get(url: str) -> tuple[int, dict]:
    try:
        with urllib.request.urlopen(url, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def test_dealbot_handler_routes():
    assert issubclass(dealbot_main.handler, http.server.BaseHTTPRequestHandler)
    srv = http.server.HTTPServer(("127.0.0.1", 0), dealbot_main.handler)
    try:
        port = srv.server_port
        thread = threading.Thread(target=lambda: [srv.handle_request() for _ in range(4)], daemon=True)
        thread.start()

        for path in ("/", "/healthz", "/api/health"):
            status, body = _http_get(f"http://127.0.0.1:{port}{path}")
            assert status == 200
            assert body["ok"] is True
            assert body["service"] == "dealbot"

        status_404, body_404 = _http_get(f"http://127.0.0.1:{port}/nonexistent-route")
        assert status_404 == 404
        assert body_404["ok"] is False
        thread.join(timeout=5)
    finally:
        srv.server_close()


def test_dealbot_standalone_import_without_repo_root():
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    script = (
        "import os, sys, pathlib, importlib.util; "
        "root = pathlib.Path.cwd().parent.resolve(); "
        "sys.path = [p for p in sys.path if p and pathlib.Path(p).resolve() != root]; "
        "sys.path.insert(0, os.getcwd()); "
        "spec = importlib.util.spec_from_file_location('api_index', pathlib.Path('api/index.py')); "
        "mod = importlib.util.module_from_spec(spec); "
        "spec.loader.exec_module(mod); "
        "assert hasattr(mod, 'handler')"
    )
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(REPO_ROOT / "dealbot"),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stderr: {proc.stderr}"


def test_root_vercel_config_targets_node_wrapper():
    cfg = json.loads((REPO_ROOT / "vercel.json").read_text(encoding="utf-8"))
    assert cfg["framework"] is None
    assert "api/index.mjs" in cfg["functions"]
    assert "src" in cfg["functions"]["api/index.mjs"]["includeFiles"]
    assert (REPO_ROOT / "api" / "index.mjs").exists()
    assert (REPO_ROOT / ".vercelignore").exists()

    dealbot_cfg = json.loads((REPO_ROOT / "dealbot" / "vercel.json").read_text(encoding="utf-8"))
    assert dealbot_cfg["framework"] == "python"
    assert dealbot_cfg["buildCommand"] == ""
    assert dealbot_cfg["outputDirectory"] == "public"
    assert dealbot_cfg["rewrites"][0]["destination"] == "/api/index"
    assert (REPO_ROOT / "dealbot" / "api" / "index.py").exists()
