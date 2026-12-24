"""Launch the local Chrome workspace using a dedicated Box-Agent test profile."""

import argparse
import http.client
import os
import socket
import subprocess
import sys
import time
import webbrowser
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))


def test_settings(profile: Path) -> tuple[str, Path]:
    """Read the model name without loading credentials into the launcher."""
    from box_agent.browser_host.model import TEST_GATEWAY

    config = profile.resolve() / "config"
    try:
        data = yaml.safe_load((config / "config.yaml").read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, yaml.YAMLError):
        raise ValueError("请检查测试目录下的 config/config.yaml。") from None
    if not isinstance(data, dict) or str(data.get("api_base", "")).rstrip("/") != TEST_GATEWAY:
        raise ValueError("仅支持专用测试环境，请检查 api_base。")
    model = data.get("model")
    if not isinstance(model, str) or not model.strip():
        raise ValueError("请在测试配置中指定 model。")
    auth = config / "auth.json"
    if auth.resolve().parent != config:
        raise ValueError("登录文件必须位于专用测试目录中。")
    return model.strip(), auth


def workspace_running(port: int) -> bool:
    """Identify the loopback workspace without a redirect or a system proxy."""
    client = http.client.HTTPConnection("127.0.0.1", port, timeout=1)
    try:
        client.request("GET", "/runtime/worker.js")
        response = client.getresponse()
        source = response.read(65536)
        return response.status == 200 and b"BrowserSession" in source and b"kernel.zip" in source
    except (OSError, http.client.HTTPException):
        return False
    finally:
        client.close()


def open_browser(port: int) -> None:
    url = f"http://127.0.0.1:{port}/"
    for key in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
        if key in os.environ:
            chrome = Path(os.environ[key]) / "Google/Chrome/Application/chrome.exe"
            if chrome.is_file():
                subprocess.Popen([str(chrome), url])
                return
    webbrowser.open(url)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--web-root", type=Path, required=True)
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--test-profile", type=Path, required=True)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--open-chrome", action="store_true")
    parser.add_argument("--bash", type=Path)
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("--port must be in 1..65535")
    if args.open_chrome:
        try:
            with socket.socket() as probe:
                probe.bind(("127.0.0.1", args.port))
        except OSError:
            if workspace_running(args.port):
                open_browser(args.port)
                return 0
            parser.error("本机端口已被占用，请使用 --port 指定其他端口。")
    # Set the process-local profile before importing any Box-Agent modules.
    os.environ["BOX_AGENT_HOME"] = str(args.test_profile.resolve())
    try:
        model, auth = test_settings(args.test_profile)
    except ValueError as exc:
        parser.error(str(exc))
    command = [
        sys.executable, "-m", "box_agent.browser_host",
        "--web-root", str(args.web_root.resolve()), "--workspace", str(args.workspace.resolve()),
        "--model", model, "--auth-file", str(auth), "--port", str(args.port),
    ]
    if args.bash:
        command.extend(["--bash", str(args.bash.resolve())])
    with subprocess.Popen(command, cwd=ROOT) as host:
        try:
            if args.open_chrome:
                deadline = time.monotonic() + 45
                while host.poll() is None and time.monotonic() < deadline:
                    if workspace_running(args.port):
                        try:
                            open_browser(args.port)
                        except (OSError, webbrowser.Error):
                            print(f"请手动访问 http://127.0.0.1:{args.port}/", file=sys.stderr)
                        break
                    time.sleep(0.2)
            return host.wait()
        except KeyboardInterrupt:
            # A console Ctrl+C reaches both processes on Windows.
            try:
                return host.wait(timeout=5)
            except subprocess.TimeoutExpired:
                host.terminate()
                return 130


if __name__ == "__main__":
    raise SystemExit(main())
