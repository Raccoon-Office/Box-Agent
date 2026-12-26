"""Exercise the four material CLIs with a legacy stdout and an offline provider."""

import base64
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import subprocess
import sys
from threading import Thread
from urllib.parse import urlsplit

from PIL import Image
import pytest

from tests.skill_bundles import requires_bundle

pytestmark = requires_bundle("presentation-design")


SCRIPTS = (Path(__file__).resolve().parents[1] / "box_agent/skills/presentation-design"
           / "skills/sn-ppt-design-tools/scripts")
LABEL = "配图🌏"


@pytest.fixture(scope="module")
def local_provider():
    png = io.BytesIO()
    Image.new("RGB", (4, 3), "red").save(png, format="PNG")
    responses = {
        "/search": {"organic": [{"title": LABEL}]},
        "/images": {"images": [{"title": LABEL}]},
        "/generate": {"data": [{"b64_json": base64.b64encode(png.getvalue()).decode("ascii")}]},
    }

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.end_headers()
            self.wfile.write(png.getvalue())

        def do_POST(self):
            # Drain the request before closing an HTTP/1.0 response. An unread
            # body can turn the close into a reset, even after a logged 200.
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if length < 0:
                    raise ValueError("Negative content length")
                json.loads(self.rfile.read(length))
            except ValueError:
                self.send_error(400, "Invalid JSON body")
                return
            payload = json.dumps(responses[self.path]).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05})
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", png.getvalue()
        finally:
            server.shutdown()
            thread.join()


def test_local_provider_rejects_incomplete_json_body(local_provider):
    service, _ = local_provider
    address = urlsplit(service)
    connection = HTTPConnection(address.hostname, address.port, timeout=5)
    try:
        connection.request("POST", "/images", body=b'{"q":',
                           headers={"Content-Type": "application/json"})
        response = connection.getresponse()
        response.read()
        assert response.status == 400
    finally:
        connection.close()


@pytest.mark.parametrize("tool", ["web_search", "image_search", "image_generate", "fetch_image"])
def test_standalone_cli_preserves_unicode_in_results_and_image_paths(tool, tmp_path, local_provider):
    service, png = local_provider
    asset_name = f"assets/{LABEL}.png"
    image_args = ["--deck-dir", str(tmp_path), "--output", asset_name]
    arguments = {
        "web_search": [LABEL],
        "image_search": [LABEL],
        "image_generate": ["--prompt", LABEL, *image_args],
        "fetch_image": [f"{service}/picture", *image_args],
    }
    env = {
        **os.environ, "PYTHONIOENCODING": "cp1252:strict", "PYTHONUTF8": "0",
        "NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1",
        "SN_PPT_ENV_FILE": str(tmp_path / "no-provider.env"),
        "SN_PPT_WEB_SEARCH_URL": f"{service}/search",
        "SN_PPT_IMAGE_SEARCH_URL": f"{service}/images",
        "SN_PPT_IMAGE_GEN_URL": f"{service}/generate",
        "SN_PPT_WEB_SEARCH_API_KEY": "fixture",
        "SN_PPT_IMAGE_SEARCH_API_KEY": "fixture",
        "SN_PPT_IMAGE_GEN_API_KEY": "fixture",
        "SN_PPT_IMAGE_GEN_MODEL": "fixture",
    }
    proc = subprocess.run([sys.executable, str(SCRIPTS / f"{tool}.py"), *arguments[tool]],
                          cwd=tmp_path, env=env, capture_output=True, timeout=15)
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    assert LABEL.encode("utf-8") in proc.stdout
    result = json.loads(proc.stdout.decode("utf-8"))
    assert result["status"] == "ok"
    if tool in {"web_search", "image_search"}:
        assert result["results"][0]["title"] == LABEL
    else:
        assert Path(result["output"]) == tmp_path / asset_name
        assert Path(result["output"]).read_bytes() == png
        with Image.open(result["inspect"]) as view:
            assert view.format == "JPEG"


def test_local_provider_waits_for_complete_post_body(local_provider):
    import select

    service, _ = local_provider
    url = urlsplit(service)
    connection = HTTPConnection(url.hostname, url.port, timeout=5)
    body = json.dumps({"query": LABEL}).encode("utf-8")
    try:
        connection.putrequest("POST", "/images")
        connection.putheader("Content-Length", str(len(body)))
        connection.endheaders()
        connection.send(body[:1])
        # The fixture must not respond/close while the client is still sending.
        readable, _, _ = select.select([connection.sock], [], [], 0.2)
        early_response = bool(readable)
        connection.send(body[1:])
        response = connection.getresponse()
        assert response.status == 200
        assert json.loads(response.read())["images"][0]["title"] == LABEL
        assert not early_response, "provider closed/responded before consuming the POST body"
    finally:
        connection.close()
