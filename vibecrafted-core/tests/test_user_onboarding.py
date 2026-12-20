from __future__ import annotations

import io
import json
import os
import pty
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pytest
from vibecrafted_core import cli
from vibecrafted_core.server_config import (
    config_path,
    load_housekeeping_config,
    load_server_config,
    load_terminal_config,
)
from vibecrafted_core.user_onboarding import (
    UserOnboardingError,
    UserPreferences,
    apply_preferences,
    dispatch_config_onboard,
    explain_result,
    maybe_first_interactive_config,
    onboarding_is_complete,
    run_tui,
    serve_http,
    start_http_thread,
    wizard_blocked_reason,
)


class FakeTTY(io.StringIO):
    def isatty(self) -> bool:
        return True


def _clear_ci(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "CI",
        "GITHUB_ACTIONS",
        "GITLAB_CI",
        "BUILDKITE",
        "TF_BUILD",
        "VIBECRAFTED_NONINTERACTIVE",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LANG", "C")


def _existing_config(home: Path) -> Path:
    path = home / ".config" / "vibecrafted" / "config.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "# keep this header\n"
        "[agents.codex]\n"
        'model = "keep-me"\n'
        "\n"
        "[tools.vc-frame]\n"
        'url = "http://127.0.0.1:9999"\n',
        encoding="utf-8",
    )
    return path


def test_apply_writes_allowed_tables_and_preserves_others(tmp_path: Path) -> None:
    path = _existing_config(tmp_path)
    result = apply_preferences(
        UserPreferences(
            quick_cmd_profile="personal",
            ensure_zshrc=False,
            housekeeping_enabled=True,
            first_agent="grok",
        ),
        operator_home=tmp_path,
        surface="cli-tui",
    )
    text = path.read_text(encoding="utf-8")
    assert "# keep this header" in text
    assert 'model = "keep-me"' in text
    assert 'url = "http://127.0.0.1:9999"' in text
    assert "auto_execute" not in text
    assert result.first_action == "vibecrafted init grok"
    assert result.seeded_server is True
    assert "agents" in result.preserved_tables
    assert "tools" in result.preserved_tables
    assert load_terminal_config(path).quick_cmd_profile == "personal"
    assert load_housekeeping_config(path).enabled is True
    assert load_housekeeping_config(path).auto_execute is False
    assert load_server_config(path).bind_host == "127.0.0.1"
    assert onboarding_is_complete(path)
    assert "vibecrafted init grok" in explain_result(result)


def test_apply_does_not_clobber_existing_server_table(tmp_path: Path) -> None:
    path = tmp_path / ".config" / "vibecrafted" / "config.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "[server]\n"
        'bind_host = "127.0.0.1"\n'
        "port = 4040\n"
        'public_url = "http://127.0.0.1:4040"\n',
        encoding="utf-8",
    )
    result = apply_preferences(
        UserPreferences(ensure_zshrc=False),
        operator_home=tmp_path,
        surface="gui",
    )
    assert result.seeded_server is False
    assert load_server_config(path).port == 4040


def test_apply_rejects_unknown_profile_and_agent(tmp_path: Path) -> None:
    with pytest.raises(UserOnboardingError, match="quick_cmd_profile"):
        apply_preferences(
            UserPreferences(quick_cmd_profile="secret", ensure_zshrc=False),
            operator_home=tmp_path,
            surface="cli-tui",
        )
    with pytest.raises(UserOnboardingError, match="first_agent"):
        apply_preferences(
            UserPreferences(first_agent="swarm", ensure_zshrc=False),
            operator_home=tmp_path,
            surface="cli-tui",
        )
    assert not config_path(operator_home=tmp_path).is_file()


def test_tui_cancel_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear_ci(monkeypatch)
    stdin = FakeTTY("q\n")
    stdout = FakeTTY()
    code = run_tui(
        operator_home=tmp_path,
        force=True,
        language="en",
        stdin=stdin,
        stdout=stdout,
    )
    assert code == 0
    assert "Cancelled" in stdout.getvalue()
    assert not config_path(operator_home=tmp_path).is_file()


def test_tui_finish_and_second_launch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear_ci(monkeypatch)
    stdin = FakeTTY("\n\n\nn\n\n\ny\n")
    stdout = FakeTTY()
    code = run_tui(
        operator_home=tmp_path,
        language="en",
        stdin=stdin,
        stdout=stdout,
    )
    assert code == 0
    path = config_path(operator_home=tmp_path)
    first = path.read_text(encoding="utf-8")
    assert "vibecrafted init claude" in stdout.getvalue()
    assert onboarding_is_complete(path)

    again = FakeTTY()
    code = run_tui(
        operator_home=tmp_path,
        language="en",
        stdin=FakeTTY("y\n"),
        stdout=again,
    )
    assert code == 0
    assert "already completed" in again.getvalue()
    assert path.read_text(encoding="utf-8") == first


def test_http_get_post_cancel_and_second_launch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear_ci(monkeypatch)
    server, url, thread = start_http_thread(
        operator_home=tmp_path, force=False, language="en"
    )
    try:
        with urllib.request.urlopen(url, timeout=5) as response:
            html = response.read().decode("utf-8")
        assert "What it is" in html
        assert "How it works" in html

        with urllib.request.urlopen(url + "api/user-onboard", timeout=5) as response:
            state = json.loads(response.read())
        assert state["schema"] == "vibecrafted.user-onboarding.v1"

        cancel = urllib.request.Request(
            url + "api/user-onboard/cancel", data=b"{}", method="POST"
        )
        with urllib.request.urlopen(cancel, timeout=5) as response:
            payload = json.loads(response.read())
        assert payload["written"] is False
        assert not config_path(operator_home=tmp_path).is_file()
        thread.join(timeout=2)
        assert not thread.is_alive()

        server, url, thread = start_http_thread(
            operator_home=tmp_path, force=False, language="en"
        )

        body = json.dumps(
            {
                "quick_cmd_profile": "product",
                "ensure_zshrc": False,
                "housekeeping_enabled": False,
                "first_agent": "codex",
            }
        ).encode()
        apply = urllib.request.Request(
            url + "api/user-onboard",
            data=body,
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(apply, timeout=5) as response:
            applied = json.loads(response.read())
        assert applied["first_action"] == "vibecrafted init codex"
        assert onboarding_is_complete(operator_home=tmp_path)
        thread.join(timeout=2)
        assert not thread.is_alive()

        server, url, thread = start_http_thread(
            operator_home=tmp_path, force=False, language="en"
        )

        with pytest.raises(urllib.error.HTTPError) as err:
            urllib.request.urlopen(
                urllib.request.Request(
                    url + "api/user-onboard",
                    data=body,
                    method="POST",
                    headers={"Content-Type": "application/json"},
                ),
                timeout=5,
            )
        assert err.value.code == 409
    finally:
        server.shutdown()
        thread.join(timeout=2)


def test_http_refuses_non_loopback() -> None:
    with pytest.raises(UserOnboardingError, match="loopback"):
        serve_http(host="0.0.0.0", serve_forever=False, open_browser=False)


def test_wizard_blocked_in_ci_but_json_is_discovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_ci(monkeypatch)
    monkeypatch.setenv("CI", "1")
    assert wizard_blocked_reason(["config", "onboard"], require_tty=False)
    monkeypatch.delenv("CI")
    assert (
        wizard_blocked_reason(["config", "onboard", "--json"], require_tty=False)
        is None
    )


def test_cli_json_and_usage(capsys, monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_ci(monkeypatch)
    assert cli.main(["config", "onboard", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["schema"] == "vibecrafted.user-onboarding.v1"
    assert cli.main(["config"]) == 2
    err = capsys.readouterr().err
    assert "config onboard" in err
    assert "ensure-zshrc" in err


def test_apply_preserves_config_symlink_and_target_content(tmp_path: Path) -> None:
    target = _existing_config(tmp_path)
    link = tmp_path / "linked-config.toml"
    link.symlink_to(target)
    result = apply_preferences(
        UserPreferences(ensure_zshrc=False), surface="cli-tui", path=link
    )
    assert link.is_symlink()
    assert result.path == link
    assert 'model = "keep-me"' in target.read_text(encoding="utf-8")
    assert onboarding_is_complete(target)


def test_cli_http_refuses_non_loopback(capsys) -> None:
    args = SimpleNamespace(
        json=False,
        http=True,
        force=False,
        no_open=True,
        host="8.8.8.8",
        port=0,
    )
    assert dispatch_config_onboard(args) == 1
    assert "loopback" in capsys.readouterr().err


def test_maybe_first_interactive_config_skips_when_complete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear_ci(monkeypatch)
    apply_preferences(
        UserPreferences(ensure_zshrc=False),
        operator_home=tmp_path,
        surface="cli-tui",
    )
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / ".config"))
    monkeypatch.setattr(
        "vibecrafted_core.user_onboarding.stdio_is_interactive",
        lambda **_k: True,
    )
    monkeypatch.setattr(
        "vibecrafted_core.user_onboarding.is_noninteractive_env",
        lambda **_k: False,
    )
    assert maybe_first_interactive_config() is None


def test_cli_auto_starts_tui_when_incomplete(
    monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    _clear_ci(monkeypatch)
    monkeypatch.setattr(
        "vibecrafted_core.user_onboarding.stdio_is_interactive",
        lambda **_k: True,
    )
    monkeypatch.setattr(
        "vibecrafted_core.user_onboarding.is_noninteractive_env",
        lambda **_k: False,
    )
    monkeypatch.setattr(
        "vibecrafted_core.user_onboarding.onboarding_is_complete",
        lambda **_k: False,
    )
    monkeypatch.setattr(
        "vibecrafted_core.user_onboarding.run_tui",
        lambda **_k: 0,
    )
    assert cli.main(["config"]) == 0


def test_explicit_cli_onboard_reopens_editor_without_force(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, object] = {}
    monkeypatch.setattr(
        "vibecrafted_core.user_onboarding.run_tui",
        lambda **kwargs: seen.update(kwargs) or 0,
    )
    args = SimpleNamespace(json=False, http=False, force=False, no_open=False)
    assert dispatch_config_onboard(args) == 0
    assert seen["force"] is True


def test_bare_cli_auto_starts_tui_when_incomplete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_ci(monkeypatch)
    monkeypatch.setattr(
        "vibecrafted_core.user_onboarding.stdio_is_interactive", lambda **_k: True
    )
    monkeypatch.setattr(
        "vibecrafted_core.user_onboarding.is_noninteractive_env", lambda **_k: False
    )
    monkeypatch.setattr(
        "vibecrafted_core.user_onboarding.onboarding_is_complete", lambda **_k: False
    )
    monkeypatch.setattr("vibecrafted_core.user_onboarding.run_tui", lambda **_k: 0)
    assert cli.main([]) == 0


def test_tui_pty_writes_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import threading

    _clear_ci(monkeypatch)
    monkeypatch.setenv("HOME", str(tmp_path))
    env = os.environ.copy()
    env["HOME"] = str(tmp_path)
    env["XDG_CONFIG_HOME"] = str(tmp_path / "xdg-config")
    env["LANG"] = "C"
    env.pop("CI", None)
    env.pop("GITHUB_ACTIONS", None)
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1])
    code = (
        "from pathlib import Path\n"
        "from vibecrafted_core.user_onboarding import run_tui\n"
        f"raise SystemExit(run_tui(operator_home=Path({str(tmp_path)!r}), language='en'))\n"
    )
    master_fd, slave_fd = pty.openpty()
    proc = subprocess.Popen(
        [sys.executable, "-c", code],
        stdin=slave_fd,
        stdout=slave_fd,
        stderr=slave_fd,
        env=env,
        close_fds=True,
    )
    os.close(slave_fd)
    chunks: list[bytes] = []

    def _drain() -> None:
        while True:
            try:
                chunk = os.read(master_fd, 1024)
            except OSError:
                return
            if not chunk:
                return
            chunks.append(chunk)

    reader = threading.Thread(target=_drain, daemon=True)
    reader.start()
    try:
        os.write(master_fd, b"\n\n\nn\n\n\ny\n")
        assert proc.wait(timeout=15) == 0
    finally:
        os.close(master_fd)
        reader.join(timeout=2)
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
    output = b"".join(chunks).decode("utf-8", errors="replace")
    path = config_path(operator_home=tmp_path)
    assert onboarding_is_complete(path)
    text = path.read_text(encoding="utf-8")
    assert 'first_agent = "claude"' in text
    assert load_terminal_config(path).quick_cmd_profile == "product"
    assert "vibecrafted init claude" in output
