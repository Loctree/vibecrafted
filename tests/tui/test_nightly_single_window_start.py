"""Single-window Vibecrafted Nightly project open and --no-terminal contract.

Proves two guarantees end to end:
1. `vc-start --no-terminal` and `vc-start resume --no-terminal` prepare/create/
   resurrect/recover the project vc-frame session in the background, emit a
   machine-readable `vibecrafted.start-prepared.v1` JSON line on stdout, and
   NEVER invoke `vc-terminal` even without a TTY.
2. `Vibecrafted` AppDelegate / CommandDeckShell / NativeFrameDeckView wire
   `openProject()` through `NativeFrameProjectOpen` and `NativeFrameSessionRequest`
   so GhosttyKit builds stay inside the single native window.

𝚅𝚒𝚋𝚎𝚌𝚛𝚊𝚏𝚝𝚎𝚍. with AI Agents by Vetcoders (c)2024-2026 LibraxisAI
"""

from __future__ import annotations

import json
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

_TUI_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TUI_TESTS_DIR not in sys.path:
    sys.path.insert(0, _TUI_TESTS_DIR)

from test_start_workspace_contract import (
    DECK,
    OWNER_CLI,
    REPO_ROOT,
    SHELL_SH,
    SOURCE_CORE_DIR,
    Scene,
    _attaches,
    _write,
)

APP_DIR = REPO_ROOT / "vibecrafted-app/shell-agent/app/Vibecrafted"
COMMAND_DECK_DIR = APP_DIR / "CommandDeck"


def _arm_fail_loud_terminal(scene: Scene, sentinel: Path) -> None:
    """Replace the fixture vc-terminal wrapper with a tripwire that fails loudly."""
    _write(
        scene.generation / "bin" / "vc-terminal",
        f"#!{sys.executable}\n"
        "import json, sys\n"
        f"with open({str(sentinel)!r}, 'a', encoding='utf-8') as fh:\n"
        "    fh.write(json.dumps({'argv': sys.argv[1:]}) + '\\n')\n"
        "sys.stderr.write('FORBIDDEN: external vc-terminal spawned under --no-terminal\\n')\n"
        "sys.exit(99)\n",
    )


def _prepare_installed_product_config(scene: Scene) -> None:
    """Populate the product resources `_vetcoders_product_entry_prepare` requires."""
    _write(
        scene.config_dir / "pane-python",
        f'#!/bin/sh\nexec {shlex.quote(sys.executable)} "$@"\n',
    )
    for helper_name in ("vc-start-here.py", "vc-agent-workshop.py"):
        target = scene.config_dir / helper_name
        target.write_text("# fixture helper\n", encoding="utf-8")
    # Match real `workspace_catalog.resolve_project_destination`, which derives
    # the workspace label from `--root` when `--requested-session` is empty
    # (the exact form `vc-start resume` passes).
    _write(
        scene.owner,
        OWNER_CLI.replace(
            "  if ((destination)); then\n"
            '    echo "VIBECRAFTED_REQUESTED_FRAME_SESSION=$requested"\n'
            '    echo "VIBECRAFTED_OPERATOR_SESSION=$requested"\n',
            "  if ((destination)); then\n"
            '    if [[ -z "$requested" && -n "$root" ]]; then\n'
            '      requested="$(basename "$root")"\n'
            "    fi\n"
            '    echo "VIBECRAFTED_REQUESTED_FRAME_SESSION=$requested"\n'
            '    echo "VIBECRAFTED_OPERATOR_SESSION=$requested"\n',
            1,
        ),
    )


def _run_deck_start(
    scene: Scene,
    args: list[str],
    *,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run the real deck `cmd_start` through the checkout shell without a TTY."""
    _prepare_installed_product_config(scene)
    cmd_start_body = (
        DECK.read_text(encoding="utf-8")
        .split("cmd_start() {", 1)[1]
        .split("\n}\n", 1)[0]
    )
    argv_shell = " ".join(shlex.quote(a) for a in args)
    script = (
        f"export VIBECRAFTED_CORE_DIR={shlex.quote(str(SOURCE_CORE_DIR))}\n"
        f"source {shlex.quote(str(SHELL_SH))}\n"
        f"_vetcoders_vc_frame_loaded_root={shlex.quote(str(REPO_ROOT))}\n"
        "_is_help_flag() { return 1; }\n"
        "_script_owner_root() { return 0; }\n"
        "_ensure_helpers_loaded() { return 0; }\n"
        f"cmd_start() {{{cmd_start_body}\n}}\n"
        f"cmd_start {argv_shell}\n"
    )
    env = scene.env(
        {
            "VIBECRAFTED_PREFER_REPO_VC_FRAME": "1",
            "VIBECRAFTED_VC_FRAME_BIN": str(scene.generation / "bin/vc-frame"),
            **(extra_env or {}),
        }
    )
    return subprocess.run(
        ["/bin/bash", "-c", script],
        cwd=str(scene.root),
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def _parse_prepared_json(stdout: str) -> dict[str, str]:
    lines = [line.strip() for line in stdout.splitlines() if line.strip()]
    assert len(lines) == 1, f"Expected pure single JSON line on stdout, got: {stdout!r}"
    payload = json.loads(lines[0])
    assert payload.get("schema") == "vibecrafted.start-prepared.v1", payload
    return payload


@pytest.mark.parametrize("mode", ["resume", "start"])
def test_no_terminal_creates_missing_session_without_spawning_vc_terminal(
    tmp_path: Path, mode: str
) -> None:
    scene = Scene(tmp_path, project="alpha-proj", git=True)
    sentinel = tmp_path / "terminal-tripwire.jsonl"
    _arm_fail_loud_terminal(scene, sentinel)

    args = (
        ["resume", "--no-terminal", "--repo", str(scene.root)]
        if mode == "resume"
        else ["--no-terminal", "--repo", str(scene.root)]
    )
    result = _run_deck_start(scene, args)

    assert result.returncode == 0, f"stderr:\n{result.stderr}\nstdout:\n{result.stdout}"
    assert not sentinel.exists(), (
        f"External vc-terminal spawned: {sentinel.read_text()}"
    )
    payload = _parse_prepared_json(result.stdout)
    assert payload["root"] == str(scene.root.resolve())
    assert payload["session"] in scene.live()
    assert not _attaches(scene.calls())


@pytest.mark.parametrize("mode", ["resume", "start"])
def test_no_terminal_reuses_live_session_without_spawning_vc_terminal(
    tmp_path: Path, mode: str
) -> None:
    scene = Scene(tmp_path, project="beta-proj", live=("beta-proj",), git=True)
    sentinel = tmp_path / "terminal-tripwire.jsonl"
    _arm_fail_loud_terminal(scene, sentinel)

    args = (
        ["resume", "--no-terminal", "--repo", str(scene.root)]
        if mode == "resume"
        else ["--no-terminal", "--repo", str(scene.root)]
    )
    result = _run_deck_start(scene, args)

    assert result.returncode == 0, f"stderr:\n{result.stderr}\nstdout:\n{result.stdout}"
    assert not sentinel.exists(), (
        f"External vc-terminal spawned: {sentinel.read_text()}"
    )
    payload = _parse_prepared_json(result.stdout)
    assert payload["session"] == "beta-proj"
    assert payload["root"] == str(scene.root.resolve())
    assert "beta-proj" in scene.live()


def test_no_terminal_resume_preserves_dead_session_and_creates_recovery(
    tmp_path: Path,
) -> None:
    scene = Scene(tmp_path, project="gamma-proj", dead=("gamma-proj",), git=True)
    sentinel = tmp_path / "terminal-tripwire.jsonl"
    _arm_fail_loud_terminal(scene, sentinel)

    result = _run_deck_start(
        scene, ["resume", "--no-terminal", "--repo", str(scene.root)]
    )

    assert result.returncode == 0, f"stderr:\n{result.stderr}\nstdout:\n{result.stdout}"
    assert not sentinel.exists(), (
        f"External vc-terminal spawned: {sentinel.read_text()}"
    )
    payload = _parse_prepared_json(result.stdout)
    assert payload["session"] != "gamma-proj"
    assert payload["session"] in scene.live()
    assert "gamma-proj" in scene.dead()


def test_no_terminal_start_resurrects_dead_session_in_place(tmp_path: Path) -> None:
    scene = Scene(tmp_path, project="delta-proj", dead=("delta-proj",), git=True)
    sentinel = tmp_path / "terminal-tripwire.jsonl"
    _arm_fail_loud_terminal(scene, sentinel)

    result = _run_deck_start(scene, ["--no-terminal", "--repo", str(scene.root)])

    assert result.returncode == 0, f"stderr:\n{result.stderr}\nstdout:\n{result.stdout}"
    assert not sentinel.exists(), (
        f"External vc-terminal spawned: {sentinel.read_text()}"
    )
    payload = _parse_prepared_json(result.stdout)
    assert payload["session"] == "delta-proj"
    assert "delta-proj" in scene.live()
    assert "delta-proj" not in scene.dead()


@pytest.mark.parametrize("mode", ["resume", "start"])
def test_no_terminal_refuses_foreign_owner_collision_without_spawning_terminal(
    tmp_path: Path, mode: str
) -> None:
    scene = Scene(tmp_path, project="shared-proj", live=("shared-proj",), git=True)
    sentinel = tmp_path / "terminal-tripwire.jsonl"
    _arm_fail_loud_terminal(scene, sentinel)
    sock = tmp_path / "sock"
    sock.mkdir(exist_ok=True)
    foreign_root = tmp_path / "elsewhere-proj"
    foreign_root.mkdir()
    Path(f"{scene.owner_log}.owners").write_text(
        f"shared-proj\t{sock}\t{foreign_root.resolve()}\n", encoding="utf-8"
    )

    args = (
        ["resume", "--no-terminal", "--repo", str(scene.root)]
        if mode == "resume"
        else ["--no-terminal", "--repo", str(scene.root)]
    )
    result = _run_deck_start(scene, args)

    assert result.returncode == 3, f"stderr:\n{result.stderr}\nstdout:\n{result.stdout}"
    assert not sentinel.exists(), (
        f"External vc-terminal spawned: {sentinel.read_text()}"
    )
    assert "vibecrafted.start-prepared.v1" not in result.stdout


def test_no_terminal_refuses_new_host_combination(tmp_path: Path) -> None:
    scene = Scene(tmp_path, project="epsilon-proj", git=True)
    sentinel = tmp_path / "terminal-tripwire.jsonl"
    _arm_fail_loud_terminal(scene, sentinel)

    result = _run_deck_start(
        scene, ["--new-host", "--no-terminal", "--repo", str(scene.root)]
    )

    assert result.returncode == 2, f"stderr:\n{result.stderr}"
    assert "--new-host" in result.stderr and "--no-terminal" in result.stderr
    assert not sentinel.exists()


def test_swift_open_project_routes_into_native_frame_session_request() -> None:
    delegate = (APP_DIR / "AppDelegate.swift").read_text(encoding="utf-8")
    open_project = delegate.split("private func openProject()", 1)[1].split(
        "private func terminalIsLive()", 1
    )[0]
    assert "NativeFrameProjectOpen.arguments(" in open_project
    assert "NativeFrameProjectOpen.parsePreparedSession(" in open_project
    assert "NativeFrameRuntimeCapability.hasGhosttyKit" in open_project
    assert "showMainWindowIfNeeded()" in open_project
    assert "requestTerminalSession(" in open_project

    app_model = (COMMAND_DECK_DIR / "AppModel.swift").read_text(encoding="utf-8")
    assert "pendingTerminalSessionRequest" in app_model
    assert "func requestTerminalSession(" in app_model

    shell = (COMMAND_DECK_DIR / "CommandDeckShell.swift").read_text(encoding="utf-8")
    assert "NativeFrameSessionRequest" in shell
    assert "sessionRequest:" in shell
    assert "pendingTerminalSessionRequest" in shell
    assert "onFrameUnavailable" in shell

    deck = (COMMAND_DECK_DIR / "NativeFrameDeckView.swift").read_text(encoding="utf-8")
    assert "let sessionRequest: NativeFrameSessionRequest?" in deck
    assert ".onChange(of: sessionRequest)" in deck
    assert "switchSession(to: request.name)" in deck


def test_swift_native_frame_scrubs_inherited_session_env_and_syncs_appearance() -> None:
    contract = (COMMAND_DECK_DIR / "NativeFrameContract.swift").read_text(
        encoding="utf-8"
    )
    resolved_body = contract.split("func resolvedEnvironment()", 1)[1].split(
        "func attachShellCommand(", 1
    )[0]
    for key in (
        "VC_FRAME",
        "VC_FRAME_SESSION_NAME",
        "VC_FRAME_PANE_ID",
        "ZELLIJ",
        "ZELLIJ_SESSION_NAME",
        "ZELLIJ_PANE_ID",
    ):
        assert f'"{key}"' in resolved_body, (
            f"NativeFrameLaunchSpec.resolvedEnvironment() must scrub {key}"
        )

    ghostty = (COMMAND_DECK_DIR / "NativeFrameGhostty.swift").read_text(
        encoding="utf-8"
    )
    assert "window?.effectiveAppearance ?? NSApp.effectiveAppearance" in ghostty
    did_move = ghostty.split("override func viewDidMoveToWindow()", 1)[1].split(
        "override func viewDidChangeEffectiveAppearance()", 1
    )[0]
    assert "syncAppearance()" in did_move
    assert "observe(\\.effectiveAppearance" in ghostty

    conf = (COMMAND_DECK_DIR / "NativeTerminal.conf").read_text(encoding="utf-8")
    assert "theme = light:vibecrafted-light,dark:vibecrafted-dark" in conf
    assert "background =" not in conf
    themes_dir = COMMAND_DECK_DIR / "Themes"
    assert (themes_dir / "vibecrafted-dark").is_file()
    assert (themes_dir / "vibecrafted-light").is_file()
    gen_xcode = (
        REPO_ROOT / "vibecrafted-app/shell-agent/scripts/generate-xcode.sh"
    ).read_text(encoding="utf-8")
    assert "ghostty/themes" in gen_xcode


def test_in_app_vc_frame_pane_keeps_vc_start_inside_embedded_window(
    tmp_path: Path,
) -> None:
    """When inside a vc-frame pane whose live attached client is verified as an
    embedded Vibecrafted app (`owns-attached-frame-session` exit 0),
    `_vetcoders_start_is_owned_terminal_child` admits direct in-app entry
    instead of escalating to external `vc-terminal`. Foreign/unverified frames
    still return 1 so inherited-host handoff remains intact.
    """
    import pty

    scene = Scene(tmp_path, project="embedded-frame-proj", git=True)
    helper = scene.generation / "vibecrafted-core/vibecrafted_core/terminal_host.py"
    helper.parent.mkdir(parents=True, exist_ok=True)
    _write(
        helper,
        f"#!{sys.executable}\n"
        "import os, sys\n"
        "if len(sys.argv) >= 3 and sys.argv[1] == 'owns-attached-frame-session':\n"
        "    want = os.environ.get('FAKE_OWNED_FRAME_SESSION', '')\n"
        "    sys.exit(0 if sys.argv[2] == want else 1)\n"
        "sys.exit(1)\n",
    )

    def _probe(owned_session: str) -> int:
        master_fd, slave_fd = pty.openpty()
        script = (
            f"export VIBECRAFTED_CORE_DIR={shlex.quote(str(SOURCE_CORE_DIR))}\n"
            f"source {shlex.quote(str(SHELL_SH))}\n"
            f"_vetcoders_vc_frame_loaded_root={shlex.quote(str(scene.generation))}\n"
            f"_vetcoders_vc_frame_owner_root() {{ printf '%s\\n' {shlex.quote(str(scene.generation))}; }}\n"
            f"_vetcoders_internal_python() {{ printf '%s\\n' {shlex.quote(sys.executable)}; }}\n"
            "export VC_FRAME=1 VC_FRAME_PANE_ID=4 VC_FRAME_SESSION_NAME=embedded-frame-proj\n"
            "_vetcoders_start_is_owned_terminal_child\n"
        )
        env = scene.env({"FAKE_OWNED_FRAME_SESSION": owned_session})
        try:
            proc = subprocess.run(
                ["/bin/bash", "-c", script],
                cwd=str(scene.root),
                env=env,
                stdin=slave_fd,
                stdout=slave_fd,
                stderr=subprocess.PIPE,
                text=True,
                timeout=15,
                check=False,
            )
            return proc.returncode
        finally:
            import os

            os.close(master_fd)
            os.close(slave_fd)

    assert _probe("embedded-frame-proj") == 0
    assert _probe("some-other-session") != 0
