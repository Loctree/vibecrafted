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
from typing import ClassVar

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
    assert "static func versionArguments()" in launch
    assert "static func parseBinaryVersion(" in launch
    assert "static func matchesVersionResponse(" in launch

    bootstrap = (COMMAND_DECK / "FrameWebAuthBootstrap.swift").read_text(
        encoding="utf-8"
    )
    assert "httpCookieStore" in bootstrap
    assert "setCookie" in bootstrap
    assert "/command/login" in bootstrap
    assert "/api/fleet/status" in bootstrap
    assert "/info/version" in bootstrap
    assert "FrameWebLaunch.isLoopback(" in bootstrap
    assert "FrameWebLaunch.matchesVersionResponse(" in bootstrap
    assert "defaultExpectedVersion(" in bootstrap
    assert "WKWebsiteDataStore(forIdentifier:" in bootstrap
    assert "WKWebsiteDataStore = .default()" not in bootstrap
    assert "WKWebsiteDataStore.default()" not in bootstrap
    assert "if !Task.isCancelled" in bootstrap

    deck = (COMMAND_DECK / "FrameWebDeckView.swift").read_text(encoding="utf-8")
    assert "let onShellShortcut: (AppShellShortcut) -> Void" in deck
    assert "onShellShortcut: (AppShellShortcut) -> Void = { _ in }" not in deck
    assert "WKWebsiteDataStore = .default()" not in deck
    assert "WKWebsiteDataStore.default()" not in deck
    assert "makeFirstResponder(" in deck
    assert "drawsBackground: false" in deck
    assert "terminalCanvasBackground" in deck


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
        version_calls = 0
        root_path_calls = 0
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
                with self.lock:
                    self.__class__.version_calls += 1
                    first = self.__class__.version_calls == 1
                if first:
                    # Simulate transient 503 during vc-frame web cold start.
                    self.send_response(503)
                    self._send_security_headers()
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                body = b"4.7.0"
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
            if path == "/":
                with self.lock:
                    self.__class__.root_path_calls += 1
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

    # Stateful mock vc-frame enforcing UNIQUE token names (matching real tokens.db)
    # and supporting --create-token, --list-tokens, and --revoke-token.
    token_db = tmp_path / "tokens.txt"
    token_db.write_text(
        "private-browser\nvibecrafted-app\nvibecrafted-app-dev-deadbeef0001\n",
        encoding="utf-8",
    )

    mock_binary = tmp_path / "mock-vc-frame"
    mock_binary.write_text(
        f"#!{sys.executable}\n"
        "import pathlib, sys\n"
        f"db = pathlib.Path({str(token_db)!r})\n"
        "args = sys.argv[1:]\n"
        "if args == ['--version']:\n"
        "    print('vc-frame 4.7.0+gfixture')\n"
        "    sys.exit(0)\n"
        "names = [l.strip() for l in db.read_text().splitlines() if l.strip()]\n"
        "if len(args) == 4 and args[:3] == ['web', '--create-token', '--token-name']:\n"
        "    name = args[3]\n"
        "    if name in names:\n"
        "        sys.stderr.write(f\"Token name '{name}' already exists\\n\")\n"
        "        sys.exit(2)\n"
        "    names.append(name)\n"
        "    db.write_text('\\n'.join(names) + '\\n')\n"
        f"    print(f'Created token successfully\\n\\n{{name}}: {valid_auth_token}')\n"
        "    sys.exit(0)\n"
        "if args == ['web', '--list-tokens']:\n"
        "    for n in names:\n"
        "        print(f'{n}: created at 2026-12-30 10:00:00')\n"
        "    sys.exit(0)\n"
        "if len(args) == 3 and args[:2] == ['web', '--revoke-token']:\n"
        "    target = args[2]\n"
        "    if target not in names:\n"
        "        sys.stderr.write('Token by that name does not exist.\\n')\n"
        "        sys.exit(2)\n"
        "    names = [n for n in names if n != target]\n"
        "    db.write_text('\\n'.join(names) + ('\\n' if names else ''))\n"
        "    print(f'Successfully revoked token: {target}')\n"
        "    sys.exit(0)\n"
        "sys.exit(2)\n",
        encoding="utf-8",
    )
    mock_binary.chmod(0o755)

    failing_binary = tmp_path / "mock-vc-frame-fail"
    failing_binary.write_text("#!/bin/sh\necho 'boom' >&2\nexit 1\n", encoding="utf-8")
    failing_binary.chmod(0o755)

    class ForeignDevServer(http.server.BaseHTTPRequestHandler):
        requests_seen: ClassVar[list[dict[str, object]]] = []
        lock = threading.Lock()

        def _record_and_reply(self, method: str) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw_body = self.rfile.read(length) if length > 0 else b""
            with self.lock:
                self.__class__.requests_seen.append(
                    {
                        "method": method,
                        "path": self.path,
                        "cookie": self.headers.get("Cookie"),
                        "body": raw_body.decode("utf-8", "replace"),
                    }
                )
            body = b"<!doctype html><html><body>random dev server</body></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            self._record_and_reply("GET")

        def do_POST(self) -> None:
            self._record_and_reply("POST")

        def log_message(self, *_: object) -> None:
            pass

    class WrongVersionServer(http.server.BaseHTTPRequestHandler):
        requests_seen: ClassVar[list[dict[str, object]]] = []
        lock = threading.Lock()

        def _record_and_reply(self, method: str) -> None:
            with self.lock:
                self.__class__.requests_seen.append(
                    {
                        "method": method,
                        "path": self.path,
                        "cookie": self.headers.get("Cookie"),
                    }
                )
            body = b"9.9.9"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            self._record_and_reply("GET")

        def do_POST(self) -> None:
            self._record_and_reply("POST")

        def log_message(self, *_: object) -> None:
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FrameWebFixture)
    foreign_server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), ForeignDevServer)
    wrong_ver_server = http.server.ThreadingHTTPServer(
        ("127.0.0.1", 0), WrongVersionServer
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    foreign_thread = threading.Thread(target=foreign_server.serve_forever, daemon=True)
    wrong_ver_thread = threading.Thread(
        target=wrong_ver_server.serve_forever, daemon=True
    )
    thread.start()
    foreign_thread.start()
    wrong_ver_thread.start()
    try:
        origin = f"http://127.0.0.1:{server.server_port}/"
        foreign_origin = f"http://127.0.0.1:{foreign_server.server_port}/"
        wrong_ver_origin = f"http://127.0.0.1:{wrong_ver_server.server_port}/"
        result = subprocess.run(
            [
                str(binary),
                origin,
                str(mock_binary),
                str(failing_binary),
                foreign_origin,
                wrong_ver_origin,
            ],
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
        # Live UAT regression: FrameWebSurfaceController must NEVER hit bare `/`
        # (which spawns random animal vc-frame sessions on launch).
        assert FrameWebFixture.root_path_calls == 0, (
            f"FrameWebSurfaceController requested bare '/' {FrameWebFixture.root_path_calls} time(s)"
        )

        # Foreign 200-everywhere server MUST NOT receive any cookie or token!
        assert len(ForeignDevServer.requests_seen) >= 1
        assert all(
            req["path"] == "/info/version" and req["method"] == "GET"
            for req in ForeignDevServer.requests_seen
        ), (
            f"Foreign server received non-version requests: {ForeignDevServer.requests_seen}"
        )
        assert all(req["cookie"] is None for req in ForeignDevServer.requests_seen), (
            f"Foreign server received Cookie header: {ForeignDevServer.requests_seen}"
        )

        # Wrong-version server MUST NOT receive any cookie or token!
        assert len(WrongVersionServer.requests_seen) >= 1
        assert all(
            req["path"] == "/info/version" and req["method"] == "GET"
            for req in WrongVersionServer.requests_seen
        ), (
            f"Wrong-version server received non-version requests: {WrongVersionServer.requests_seen}"
        )
        assert all(req["cookie"] is None for req in WrongVersionServer.requests_seen), (
            f"Wrong-version server received Cookie header: {WrongVersionServer.requests_seen}"
        )

        # 2 stable CLI logins + 1 dev CLI login + 1 controller cold login
        # + 1 invalid token + 2 retry logins (fail+pass) + 1 invalid-first recovery login
        assert FrameWebFixture.login_calls == 8
        assert FrameWebFixture.version_calls >= 2
        remaining_tokens = [
            line.strip()
            for line in token_db.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        assert "private-browser" in remaining_tokens
        assert "vibecrafted-app" not in remaining_tokens
        assert "vibecrafted-app-dev-deadbeef0001" not in remaining_tokens
        stable_remaining = [
            name
            for name in remaining_tokens
            if name.startswith("vibecrafted-app-")
            and not name.startswith("vibecrafted-app-dev-")
        ]
        dev_remaining = [
            name for name in remaining_tokens if name.startswith("vibecrafted-app-dev-")
        ]
        assert len(stable_remaining) == 1, (
            f"Expected exactly 1 active Stable managed token preserved across Dev login, got {remaining_tokens}"
        )
        assert len(dev_remaining) == 1, (
            f"Expected exactly 1 active Dev managed token after Dev login, got {remaining_tokens}"
        )
    finally:
        for srv, th in (
            (server, thread),
            (foreign_server, foreign_thread),
            (wrong_ver_server, wrong_ver_thread),
        ):
            srv.shutdown()
            srv.server_close()
            th.join(timeout=5)
