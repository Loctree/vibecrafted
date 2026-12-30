"""PR 2 contract tests for TerminalSurface, vc-frame web cookie bootstrap, and keyboard focus."""

from __future__ import annotations

import http.server
import json
import os
import shutil
import subprocess
import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SHELL = ROOT / "vibecrafted-app/shell-agent"
APP = SHELL / "app/Vibecrafted"
COMMAND_DECK = APP / "CommandDeck"


def test_terminal_surface_source_security_and_architecture_invariants() -> None:
    """PR 2 must keep zero WKScriptMessageHandler, single WKWebView owner, and loopback-only launch."""
    required_files = [
        COMMAND_DECK / "TerminalSurface.swift",
        COMMAND_DECK / "FrameWebLaunch.swift",
        COMMAND_DECK / "FrameWebAuthBootstrap.swift",
        COMMAND_DECK / "WebConsoleHost.swift",
        COMMAND_DECK / "FrameWebDeckView.swift",
    ]
    for path in required_files:
        assert path.is_file(), f"Missing PR 2 file: {path}"

    host = (COMMAND_DECK / "WebConsoleHost.swift").read_text(encoding="utf-8")
    assert host.count("WKWebView(frame:") == 1
    assert host.count("userContentController.addUserScript(") == 1

    for path in required_files:
        src = path.read_text(encoding="utf-8")
        assert "userContentController.add(" not in src, path.name
        assert "addScriptMessageHandler" not in src, path.name
        scrubbed = src.replace("no `WKScriptMessageHandler` is registered", "")
        assert "WKScriptMessageHandler" not in scrubbed, path.name
        if path.name != "WebConsoleHost.swift":
            assert "WKWebView(" not in src, (
                f"{path.name} must reuse WebConsoleSession instead of creating a second WKWebView"
            )

    launch = (COMMAND_DECK / "FrameWebLaunch.swift").read_text(encoding="utf-8")
    assert '["web", "--ip", host, "--port", String(port)]' in launch
    assert "no default port is invented" in launch

    bootstrap = (COMMAND_DECK / "FrameWebAuthBootstrap.swift").read_text(
        encoding="utf-8"
    )
    assert "httpCookieStore" in bootstrap
    assert "setCookie" in bootstrap
    assert "/command/login" in bootstrap
    assert "/api/fleet/status" in bootstrap
    assert "/info/version" in bootstrap


def _compile_terminal_surface_harness(tmp_path: Path) -> Path:
    if sys.platform != "darwin":
        pytest.skip("macOS 14+ native Swift/WebKit contract harness")
    compiler = shutil.which("swiftc")
    if not compiler:
        pytest.skip("swiftc is unavailable")
    binary = tmp_path / "terminal-surface-contract"
    target = "arm64" if os.uname().machine == "arm64" else "x86_64"
    sources = sorted(COMMAND_DECK.glob("*.swift")) + [
        APP / "ServerMenuPolicy.swift",
        APP / "NativeInstallerProcess.swift",
        APP / "LifecycleLog.swift",
        APP / "Views/MainWindowController.swift",
        SHELL / "tests/TerminalSurfaceTests.swift",
    ]
    subprocess.run(
        [
            compiler,
            "-swift-version",
            "6",
            "-target",
            f"{target}-apple-macosx14.0",
            *map(str, sources),
            "-o",
            str(binary),
        ],
        check=True,
        timeout=180,
    )
    return binary


def test_terminal_surface_live_cookie_bootstrap_and_session_persistence(
    tmp_path: Path,
) -> None:
    """Compile and run TerminalSurfaceTests against a real loopback vc-frame web wire fixture."""
    binary = _compile_terminal_surface_harness(tmp_path)

    valid_auth_token = "tok_live_fixture_42"
    valid_session_cookie = "sess_live_99"

    class FrameWebFixture(http.server.BaseHTTPRequestHandler):
        login_calls = 0
        lock = threading.Lock()

        def _has_valid_session_cookie(self) -> bool:
            raw_cookie = self.headers.get("Cookie", "")
            for part in raw_cookie.split(";"):
                name, _, val = part.strip().partition("=")
                if name == "session_token" and val == valid_session_cookie:
                    return True
            return False

        def _send_security_headers(self) -> None:
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("X-Content-Type-Options", "nosniff")

        def do_GET(self) -> None:
            if self.path == "/info/version":
                body = b"4.7.0+fixture"
                self.send_response(200)
                self._send_security_headers()
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if self.path == "/api/fleet/status":
                if not self._has_valid_session_cookie():
                    self.send_response(401)
                    self._send_security_headers()
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                body = b'{"sessions":["x9bus","vc-frame"]}'
                self.send_response(200)
                self._send_security_headers()
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            authed = "true" if self._has_valid_session_cookie() else "false"
            path = self.path.split("?", 1)[0]
            body = (
                f"<!doctype html><html><head><title>vc-frame:{path}:{authed}</title></head>"
                f'<body data-auth="{authed}" data-session="{path}">ready</body></html>'
            ).encode()
            self.send_response(200)
            self._send_security_headers()
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:
            if self.path != "/command/login":
                self.send_response(404)
                self.end_headers()
                return
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length) or b"{}")
            with self.lock:
                self.__class__.login_calls += 1
            if payload.get("auth_token") == valid_auth_token:
                body = b'{"success":true,"message":"Login successful"}'
                self.send_response(200)
                self._send_security_headers()
                self.send_header("Content-Type", "application/json")
                self.send_header(
                    "Set-Cookie",
                    f"session_token={valid_session_cookie}; HttpOnly; SameSite=Strict; Path=/; Max-Age=2419200",
                )
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                body = b'{"success":false,"message":"Invalid authentication token"}'
                self.send_response(401)
                self._send_security_headers()
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        def log_message(self, *_: object) -> None:
            pass

    mock_binary = tmp_path / "mock-vc-frame"
    mock_binary.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "web" ] && [ "$2" = "--create-token" ] && [ "$3" = "--token-name" ] && [ "$4" = "vibecrafted-app" ]; then\n'
        '  printf "Created token successfully\\n\\nvibecrafted-app: %s\\n" '
        f'"{valid_auth_token}"\n'
        "  exit 0\n"
        "fi\n"
        "exit 2\n",
        encoding="utf-8",
    )
    mock_binary.chmod(0o755)

    failing_binary = tmp_path / "mock-vc-frame-fail"
    failing_binary.write_text("#!/bin/sh\necho 'boom' >&2\nexit 1\n", encoding="utf-8")
    failing_binary.chmod(0o755)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FrameWebFixture)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        origin = f"http://127.0.0.1:{server.server_port}/"
        result = subprocess.run(
            [str(binary), origin, str(mock_binary), str(failing_binary)],
            capture_output=True,
            text=True,
            timeout=90,
            check=False,
        )
        assert result.returncode == 0, (
            f"TerminalSurfaceTests exited {result.returncode}\n"
            f"--- stdout ---\n{result.stdout}\n--- stderr ---\n{result.stderr}"
        )
        assert "TerminalSurfaceTests passed" in result.stdout
        assert (
            FrameWebFixture.login_calls == 2
        )  # 1 cold valid login + 1 invalid token test
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
