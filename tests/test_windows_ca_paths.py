"""Controlled TLS handshakes through the model SDK and MCP transport."""

import datetime as dt
import hashlib
import io
import ipaddress
import json
import select
import socket
import ssl
import sys
import threading
import zipfile
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import URLError

import httpx
import openai
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from box_agent import network_tls
from box_agent.llm.openai_client import OpenAIClient
from box_agent.tools.mcp_loader import MCPServerConnection, _mcp_http_client_options


def issue(name, parent=None, *, ca=False, wrong_host=False, expired=False):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    issuer_key, issuer = parent if parent else (key, None)
    today = dt.datetime.now(dt.timezone.utc)
    builder = (x509.CertificateBuilder().subject_name(subject)
               .issuer_name(issuer.subject if issuer else subject).public_key(key.public_key())
               .serial_number(x509.random_serial_number()).not_valid_before(today - dt.timedelta(days=2))
               .not_valid_after(today + dt.timedelta(days=-1 if expired else 2))
               .add_extension(x509.BasicConstraints(ca=ca, path_length=None), critical=True)
               .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
               .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(issuer_key.public_key()), critical=False)
               .add_extension(x509.KeyUsage(True, False, not ca, False, False, ca, ca, False, False), critical=True))
    if not ca:
        address = ipaddress.ip_address("127.0.0.2" if wrong_host else "127.0.0.1")
        builder = builder.add_extension(x509.SubjectAlternativeName([x509.IPAddress(address)]), critical=False)
        builder = builder.add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
    return key, builder.sign(issuer_key, hashes.SHA256())


@pytest.fixture(scope="module")
def chain():
    root = issue("root", ca=True)
    intermediate = issue("intermediate", root, ca=True)
    return root, intermediate


def server_context(tmp_path, chain, case):
    _, intermediate = chain
    parent = None if case == "unknown" else intermediate
    key, leaf = issue("test server", parent, expired=case == "expired", wrong_host=case == "wrong-name")
    certs = [leaf, intermediate[1]] if case not in {"missing-intermediate", "unknown"} else [leaf]
    certificate = tmp_path / "chain.pem"
    certificate.write_bytes(b"".join(cert.public_bytes(serialization.Encoding.PEM) for cert in certs))
    private = tmp_path / "key.pem"
    private.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                          serialization.NoEncryption()))
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(certificate, private)
    return context


@contextmanager
def endpoint(tmp_path, chain, case, *, tunnel_port=None, body=b"mcp"):
    context = server_context(tmp_path, chain, case)
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_CONNECT(self):
            if tunnel_port is None or self.path != f"127.0.0.1:{tunnel_port}":
                self.send_error(403)
                return
            seen.append(self.path)
            with socket.create_connection(("127.0.0.1", tunnel_port), timeout=5) as upstream:
                self.send_response(200)
                self.end_headers()
                peers = {self.connection: upstream, upstream: self.connection}
                while True:
                    ready, _, _ = select.select(list(peers), [], [], 5)
                    if not ready:
                        return
                    for source in ready:
                        data = source.recv(65536)
                        if not data:
                            return
                        peers[source].sendall(data)

        def reply(self, data, mime):
            seen.append(self.path)
            self.send_response(200)
            self.send_header("Content-Type", mime)
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            self.reply(body, "text/plain")

        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            data = {"id": "fixture", "model": "fixture", "object": "chat.completion", "created": 1,
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": "model reply"}, "finish_reason": "stop"}]}
            self.reply(json.dumps(data).encode(), "application/json")

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        server.socket = context.wrap_socket(server.socket, server_side=True)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"https://127.0.0.1:{server.server_port}", seen
        finally:
            server.shutdown()
            thread.join()


@pytest.fixture
def windows_fixture_ca(chain, monkeypatch):
    # Only append the fixture root to this process's Windows store read.
    enumerate_store = getattr(ssl, "enum_certificates", lambda store: [])
    root = chain[0][1].public_bytes(serialization.Encoding.DER)
    def windows_with_fixture(store):
        return [*enumerate_store(store), (root, "x509_asn", True)]
    monkeypatch.setattr(ssl, "enum_certificates", windows_with_fixture, raising=False)
    for key in ("REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE", "SSL_CERT_FILE", "SSL_CERT_DIR", "HTTPS_PROXY", "ALL_PROXY", "HTTP_PROXY"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("NO_PROXY", "*")
    monkeypatch.delenv("RACCOON_DISABLE_SYSTEM_CA", raising=False)
    network_tls._windows_trust.cache_clear()
    try:
        yield
    finally:
        network_tls._windows_trust.cache_clear()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows trust-store integration")
@pytest.mark.parametrize("case", ["valid", "expired", "wrong-name", "unknown", "missing-intermediate"])
@pytest.mark.asyncio
async def test_model_and_mcp_certificate_chain(case, tmp_path, chain, windows_fixture_ca):
    with endpoint(tmp_path, chain, case) as (base, seen):
        model = OpenAIClient(api_key="fixture", api_base=base, model="fixture").client.with_options(max_retries=0)
        async with model, _mcp_http_client_options(base)["httpx_client_factory"]() as mcp:
            async def model_request():
                result = await model.chat.completions.create(model="fixture", messages=[{"role":"user","content":"hello"}])
                return result.choices[0].message.content
            async def mcp_request():
                return (await mcp.get(base + "/mcp")).text
            if case == "valid":
                assert await model_request() == "model reply"
                assert await mcp_request() == "mcp"
            else:
                for call, error in ((model_request, openai.APIConnectionError), (mcp_request, httpx.ConnectError)):
                    with pytest.raises(error) as failed:
                        await call()
                    reason = repr(failed.value) + repr(failed.value.__cause__)
                    assert "CERTIFICATE_VERIFY_FAILED" in reason
                assert seen == []


@pytest.mark.skipif(sys.platform != "win32", reason="Windows trust-store integration")
@pytest.mark.parametrize(("origin_cert", "proxy_cert"), [
    ("valid", "valid"), ("valid", "unknown"), ("unknown", "valid"),
])
@pytest.mark.asyncio
async def test_model_through_https_environment_proxy(
    origin_cert, proxy_cert, tmp_path, chain, windows_fixture_ca, monkeypatch
):
    with endpoint(tmp_path, chain, origin_cert) as (base, requests):
        port = httpx.URL(base).port
        with endpoint(tmp_path, chain, proxy_cert, tunnel_port=port) as (proxy, tunnels):
            monkeypatch.setenv("NO_PROXY", "")
            monkeypatch.setenv("HTTPS_PROXY", proxy)
            model = OpenAIClient(api_key="fixture", api_base=base, model="fixture").client.with_options(max_retries=0)
            async with model:
                request = model.chat.completions.create(model="fixture", messages=[{"role": "user", "content": "hello"}])
                if origin_cert == proxy_cert == "valid":
                    assert (await request).choices[0].message.content == "model reply"
                    assert len(requests) == 1
                else:
                    with pytest.raises(openai.APIConnectionError) as failed:
                        await request
                    assert "CERTIFICATE_VERIFY_FAILED" in str(failed.value.__cause__)
                    assert requests == []
            assert tunnels == ([f"127.0.0.1:{port}"] if proxy_cert == "valid" else [])


def test_external_mcp_environment_does_not_receive_certificate_overrides(monkeypatch):
    keys = ("SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "NODE_EXTRA_CA_CERTS", "NODE_TLS_REJECT_UNAUTHORIZED")
    for key in keys:
        monkeypatch.setenv(key, "host-only-fixture")
    conn = MCPServerConnection(name="custom", command="custom", env={"REQUESTS_CA_BUNDLE": "user.pem"})
    env = conn._build_stdio_env() or {}
    assert {k: env[k] for k in keys if k in env} == {"REQUESTS_CA_BUNDLE": "user.pem"}


def test_sandbox_inherits_user_trust_without_injecting_certificates(monkeypatch, tmp_path):
    from pathlib import Path

    from box_agent.tools.jupyter_tool import SandboxEnvironment

    keys = ("SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "NODE_EXTRA_CA_CERTS", "NODE_TLS_REJECT_UNAUTHORIZED")
    for key in keys:
        monkeypatch.delenv(key, raising=False)
    sandbox = SandboxEnvironment(base_dir=tmp_path, python_path=Path(sys.executable))
    for kernel in (False, True):
        assert not set(keys).intersection(sandbox._subprocess_env(for_kernel=kernel))
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", "user.pem")
    for kernel in (False, True):
        assert sandbox._subprocess_env(for_kernel=kernel)["REQUESTS_CA_BUNDLE"] == "user.pem"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows trust-store integration")
@pytest.mark.parametrize("config", ["file", "directory", "both"])
@pytest.mark.asyncio
async def test_explicit_ca_restricts_trust_to_httpx_configuration(
    config, tmp_path, chain, windows_fixture_ca, monkeypatch
):
    allowed = issue("root", ca=True)
    allowed_chain = (allowed, issue("explicit intermediate", allowed, ca=True))
    pem = allowed[1].public_bytes(serialization.Encoding.PEM)
    directory = tmp_path / "ca"
    directory.mkdir()
    if config in {"directory", "both"}:
        # OpenSSL subject hash for CN=root. Both roots share the name, but not the key.
        other = chain[0][1].public_bytes(serialization.Encoding.PEM)
        (directory / "dcaaf7f0.0").write_bytes(pem if config == "directory" else other)
        monkeypatch.setenv("SSL_CERT_DIR", str(directory))
    if config in {"file", "both"}:
        file = tmp_path / "explicit.pem"
        file.write_bytes(pem)
        monkeypatch.setenv("SSL_CERT_FILE", str(file))

    assert network_tls.windows_ca_counts() is None
    if config != "directory":
        assert network_tls.build_ssl_context().get_ca_certs(binary_form=True) == [
            allowed[1].public_bytes(serialization.Encoding.DER)
        ]
    async with network_tls.async_http_client() as client, network_tls.async_http_client(trust_env=False) as no_env:
        with endpoint(tmp_path, allowed_chain, "valid") as (url, _):
            assert (await client.get(url + "/mcp")).status_code == 200
            with pytest.raises(httpx.ConnectError, match="CERTIFICATE_VERIFY_FAILED"):
                await no_env.get(url)
        with endpoint(tmp_path, chain, "valid") as (url, _):
            with pytest.raises(httpx.ConnectError, match="CERTIFICATE_VERIFY_FAILED"):
                await client.get(url)
            assert (await no_env.get(url + "/mcp")).status_code == 200


def test_invalid_explicit_file_does_not_fall_back(tmp_path, monkeypatch):
    monkeypatch.setattr(network_tls, "platform", "win32")
    monkeypatch.delenv("RACCOON_DISABLE_SYSTEM_CA", raising=False)
    monkeypatch.setenv("SSL_CERT_FILE", str(tmp_path / "missing.pem"))
    monkeypatch.setenv("SSL_CERT_DIR", str(tmp_path))
    assert network_tls.windows_ca_counts() is None
    with pytest.raises(FileNotFoundError):
        network_tls.build_ssl_context()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows trust-store integration")
@pytest.mark.parametrize(("allow_origin", "allow_proxy"), [(True, True), (True, False), (False, True)])
@pytest.mark.asyncio
async def test_explicit_ca_applies_to_both_https_proxy_and_origin(
    tmp_path, chain, windows_fixture_ca, monkeypatch, allow_origin, allow_proxy
):
    allowed = issue("allowed", ca=True)
    allowed_chain = (allowed, issue("allowed intermediate", allowed, ca=True))
    pem = tmp_path / "allowed.pem"
    pem.write_bytes(allowed[1].public_bytes(serialization.Encoding.PEM))
    monkeypatch.setenv("SSL_CERT_FILE", str(pem))
    with endpoint(tmp_path, allowed_chain if allow_origin else chain, "valid") as (url, requests):
        port = httpx.URL(url).port
        with endpoint(tmp_path, allowed_chain if allow_proxy else chain, "valid", tunnel_port=port) as (proxy, tunnels):
            monkeypatch.setenv("NO_PROXY", "")
            monkeypatch.setenv("HTTPS_PROXY", proxy)
            async with network_tls.async_http_client() as client:
                if allow_origin and allow_proxy:
                    assert (await client.get(url + "/mcp")).text == "mcp"
                else:
                    with pytest.raises(httpx.RequestError, match="CERTIFICATE_VERIFY_FAILED"):
                        await client.get(url + "/mcp")
                    assert not requests
            assert bool(tunnels) == allow_proxy


@pytest.fixture
def model_only_ca(tmp_path, monkeypatch):
    path = tmp_path / "model-only.pem"
    path.write_bytes(issue("model-only", ca=True)[1].public_bytes(serialization.Encoding.PEM))
    monkeypatch.setenv("SSL_CERT_FILE", str(path))


@pytest.mark.skipif(sys.platform != "win32", reason="Windows trust-store integration")
@pytest.mark.parametrize("consumer", ["cua", "runtime"])
@pytest.mark.parametrize("case", ["valid", "unknown"])
def test_native_downloads_keep_windows_trust_with_model_only_ca(
    consumer, case, tmp_path, chain, windows_fixture_ca, model_only_ca, monkeypatch
):
    from box_agent.tools import cua_install, runtime

    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as contents:
        contents.writestr("fixture.bin", b"fixture driver")
    payload = archive.getvalue()
    install_dir = tmp_path / "driver"
    monkeypatch.setenv("RACCOON_CUA_RESOURCE_DIR", str(install_dir))
    # Exercise the real download, digest and extraction. Never execute the fixture.
    monkeypatch.setattr(cua_install, "executable", lambda root: root / "fixture.bin")
    monkeypatch.setattr(cua_install, "verify_version", lambda driver: None)
    with endpoint(tmp_path, chain, case, body=payload) as (url, requests):
        monkeypatch.setattr(cua_install, "release", lambda base: (url, hashlib.sha256(payload).hexdigest()))
        destination = tmp_path / "runtime.zip"

        def download():
            if consumer == "cua":
                return cua_install.install_cua().read_bytes()
            runtime._download_url(url, destination)
            return destination.read_bytes()

        if case == "valid":
            assert download() == (b"fixture driver" if consumer == "cua" else payload)
            assert requests == ["/"]
        else:
            with pytest.raises(URLError) as error:
                download()
            assert isinstance(error.value.reason, ssl.SSLCertVerificationError)
            assert not (install_dir / "current.json").exists()
            assert not destination.exists()
            assert requests == []


@pytest.mark.skipif(sys.platform != "win32", reason="Windows trust-store integration")
@pytest.mark.parametrize("case", ["valid", "unknown"])
@pytest.mark.asyncio
async def test_native_websocket_keeps_windows_trust_with_model_only_ca(
    case, tmp_path, chain, windows_fixture_ca, model_only_ca
):
    from websockets.asyncio.client import connect
    from websockets.asyncio.server import serve

    async def reply(socket):
        await socket.send("asr fixture")

    async with serve(reply, "127.0.0.1", 0, ssl=server_context(tmp_path, chain, case)) as server:
        url = f"wss://127.0.0.1:{server.sockets[0].getsockname()[1]}"

        async def receive():
            async with connect(url, **network_tls.websocket_tls_options(url)) as socket:
                return await socket.recv()

        if case == "valid":
            assert await receive() == "asr fixture"
        else:
            with pytest.raises(ssl.SSLCertVerificationError):
                await receive()
