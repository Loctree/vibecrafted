from __future__ import annotations

import json
import shlex
from pathlib import Path

import pytest
from vibecrafted_core import doctor


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.delenv("LOCTREE_GUARD_PATH", raising=False)
    return tmp_path / "test home"


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _guard(home: Path) -> Path:
    return _write(home / ".vibecrafted/hooks/loctree_first_guard_v2.py", "")


def _hook(matcher: str, command: str) -> dict:
    return {"matcher": matcher, "hooks": [{"type": "command", "command": command}]}


def _config(home: Path, relative: str, pre: list[dict], post: list[dict]) -> Path:
    return _write(
        home / relative,
        json.dumps({"hooks": {"PreToolUse": pre, "PostToolUse": post}}),
    )


def _check(home: Path, *installed: str, **kwargs):
    return doctor._loctree_guard_parity_findings(
        home=home,
        which=lambda name: f"/bin/{name}" if name in installed else None,
        **kwargs,
    )


def test_missing_guard_is_inert_even_with_installed_cli_and_invalid_config(home):
    _write(home / ".claude/settings.json", "{")
    assert _check(home, "claude") == []


def test_explicit_and_environment_guard_paths(home, monkeypatch):
    override = home / "override"
    override.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("LOCTREE_GUARD_PATH", "~/override")
    assert [(row.level, row.component) for row in _check(home)] == [
        ("fail", "loctree-guard:script")
    ]
    assert _check(home, "claude", guard_path=home / "missing") == []


def test_three_primary_families_use_v2_directly_or_through_adapter(home):
    guard = _guard(home)
    command = f"python3 {shlex.quote(str(guard))}"
    adapter = _write(home / "hooks/adapter.py", "import loctree_first_guard_v2\n")
    delegated = f"python3 {shlex.quote(str(adapter))}"
    scoped = f'case "${{GUARD_ENABLED:-1}}" in 0) exit 0 ;; *) {delegated} ;; esac'
    _config(
        home,
        ".claude/settings.json",
        [_hook("Bash|Grep", command), _hook("Edit|Write", command)],
        [_hook("*", f"{command} --record")],
    )
    _config(
        home,
        ".codex/hooks.json",
        [_hook("*", scoped)],
        [_hook("*", f"{delegated} --record")],
    )
    _config(
        home,
        ".gemini/config/hooks.json",
        [
            _hook("run_command", command),
            _hook("grep_search", command),
            _hook("replace_file_content|write_to_file", command),
        ],
        [_hook("run_command|call_mcp_tool", f"{command} --record")],
    )

    findings = _check(home)
    assert [(row.component, row.level) for row in findings] == [
        ("loctree-guard:claude", "ok"),
        ("loctree-guard:codex", "ok"),
        ("loctree-guard:agy", "ok"),
    ]


@pytest.mark.parametrize(
    ("relative", "family", "search", "edit", "post"),
    [
        (".claude/settings.json", "claude", "Bash|Grep", "Edit", "*"),
        (
            ".gemini/config/hooks.json",
            "agy",
            "run_command|grep_search",
            "edit_file",
            "run_command|call_mcp_tool",
        ),
    ],
)
def test_missing_high_fan_in_edit_matcher(home, relative, family, search, edit, post):
    command = f"python3 {shlex.quote(str(_guard(home)))}"
    _config(
        home,
        relative,
        [_hook(search, command), _hook(edit, command)],
        [_hook(post, f"{command} --record")],
    )
    (finding,) = _check(home)
    assert (finding.component, finding.level) == (f"loctree-guard:{family}", "fail")
    assert "edit matcher" in finding.message


def test_codex_pre_search_edit_and_qualified_record(home):
    command = f"python3 {shlex.quote(str(_guard(home)))}"
    pre = [_hook("exec_command|apply_patch", command)]
    _config(home, ".codex/hooks.json", pre, [_hook("*", f"{command} --recording")])
    (finding,) = _check(home)
    assert finding.level == "fail"
    assert "PostToolUse --record" in finding.message
    assert "PreToolUse" not in finding.message
    _config(home, ".codex/hooks.json", pre, [_hook("*", f"{command} --record")])
    assert _check(home)[0].level == "ok"


@pytest.mark.parametrize(
    "program", ["loctree_first_guard.py", "echo loctree_first_guard_v2.py"]
)
def test_legacy_or_non_invocation_cannot_supply_guard_coverage(home, program):
    _guard(home)
    command = program if program.startswith("echo ") else f"python3 {program}"
    _config(
        home,
        ".codex/hooks.json",
        [_hook("*", command)],
        [_hook("*", f"{command} --record")],
    )
    (finding,) = _check(home)
    assert finding.level == "fail"
    assert "search matcher" in finding.message
    assert "edit matcher" in finding.message


def test_foreign_home_path_fails_without_exposing_account(home):
    _guard(home)
    foreign = Path("/") / "Users" / "example-account" / "loctree_first_guard_v2.py"
    command = f"python3 {foreign}"
    _config(
        home,
        ".claude/settings.json",
        [_hook("*", command)],
        [_hook("*", f"{command} --record")],
    )
    (finding,) = _check(home)
    assert finding.level == "fail"
    assert "foreign home path" in finding.message
    assert "example-account" not in finding.message


def test_missing_and_malformed_configs_return_findings(home):
    _guard(home)
    _write(home / ".claude/settings.json", "{")
    _write(home / ".gemini/settings.json", "[]")
    findings = _check(home, "codex", "gemini", "grok", "junie")
    assert [(row.component, row.level) for row in findings] == [
        ("loctree-guard:claude", "fail"),
        ("loctree-guard:codex", "fail"),
        ("loctree-guard:gemini", "warn"),
        ("loctree-guard:grok", "warn"),
        ("loctree-guard:junie", "warn"),
    ]
    assert "invalid JSON" in findings[0].message
    assert "config missing" in findings[1].message
    assert "expected a JSON object" in findings[2].message


def test_secondary_requires_active_reference_and_accepts_jsonc(home):
    guard = _guard(home)
    command = f"python3 {shlex.quote(str(guard))}"
    _config(home, ".gemini/settings.json", [_hook("*", command)], [])
    _write(
        home / ".cursor/hooks.json",
        json.dumps(
            {
                "notes": command,
                "hooks": {
                    "beforeShellExecution": [{"command": command, "disabled": True}]
                },
            }
        ),
    )
    _write(
        home / ".config/opencode/opencode.jsonc",
        '{ // Plugin config\n "plugin": ["./loctree_first_guard_v2.py"],\n}',
    )
    _write(home / ".grok/hooks/guard.py", "import loctree_first_guard_v2\n")
    _write(home / ".grok/hooks/broken.json", "{")
    assert [
        (row.component, row.level)
        for row in _check(home, "gemini", "cursor", "opencode", "grok")
    ] == [
        ("loctree-guard:gemini", "ok"),
        ("loctree-guard:grok", "ok"),
        ("loctree-guard:cursor", "warn"),
        ("loctree-guard:opencode", "ok"),
    ]


def test_doctor_run_includes_guard_findings(home, monkeypatch):
    _guard(home)
    _write(home / ".claude/settings.json", "{}")
    monkeypatch.setenv("HOME", str(home))

    def no_installer():
        raise ModuleNotFoundError

    monkeypatch.setattr(doctor, "_installer_module", no_installer)
    for check in (
        "_packaged_asset_findings",
        "_launcher_shim_findings",
        "_vc_frame_launcher_findings",
        "_vc_frame_generation_split_findings",
        "_codex_mcp_config_findings",
        "_server_supervision_findings",
        "_vc_frame_delivery_findings",
        "_vc_frame_truth_drift_findings",
        "_windows_unsupported_surface_findings",
    ):
        monkeypatch.setattr(doctor, check, list)
    assert any(
        item.component == "loctree-guard:claude" and item.level == "fail"
        for item in doctor.doctor_run()
    )


def test_codex_post_tool_use_context_flag_counts_as_recording(home):
    _guard(home)
    adapter = _write(
        home / ".codex/hooks/loctree-adopted/loct-codex-adapter.py",
        "from loctree_first_guard_v2 import main\n",
    )
    _config(
        home,
        ".codex/hooks.json",
        [_hook("*", f"python3 {shlex.quote(str(adapter))}")],
        [_hook("*", f"python3 {shlex.quote(str(adapter))} --context")],
    )
    findings = _check(home, "codex")
    assert [(row.component, row.level) for row in findings] == [
        ("loctree-guard:codex", "ok")
    ]
