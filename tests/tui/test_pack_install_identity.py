"""Pack install state must carry the pack's own source identity.

A git checkout still records ``get_repo_commit`` / ``get_repo_url`` and leaves
``repo_origin`` empty. Only the Runtime Pack projection writer fills commit,
URL, and ``repo_origin=pack-provenance`` from the pack files.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from scripts import vetcoders_install as installer

_SHA = "a1b2c3d4" * 5
_OTHER = "0123456789abcdef" * 2 + "01234567"


def _write_pack(
    generation: Path,
    *,
    sha: str | None = _SHA,
    schema: str = installer._PACK_PROVENANCE_SCHEMA,
    source: dict[str, object] | None = None,
    revisions: dict[str, object] | None = None,
) -> None:
    generation.mkdir(parents=True, exist_ok=True)
    payload: dict[str, object] = {"schema": schema}
    if revisions is None and sha is not None:
        revisions = {
            "vibecrafted": sha,
            "vc-terminal": _OTHER,
            "vc-frame": _OTHER,
        }
    if revisions is not None:
        payload["source_revisions"] = revisions
    (generation / installer.RUNTIME_PACK_PROVENANCE_NAME).write_text(
        json.dumps(payload),
        encoding="utf-8",
    )
    if source is not None:
        (generation / installer._PACK_SOURCE_PROVENANCE_NAME).write_text(
            json.dumps(source),
            encoding="utf-8",
        )


def _matching_source(sha: str = _SHA) -> dict[str, object]:
    return {
        "schema": installer._SOURCE_PROVENANCE_SCHEMA,
        "owner_repo": "vetcoders/vibecrafted",
        "source_revision": sha,
        "payload": {"schema": "vibecrafted.distribution-tree.v1"},
    }


def test_pack_identity_uses_short_sha_and_confirmed_url(tmp_path: Path) -> None:
    generation = tmp_path / "generation"
    _write_pack(generation, source=_matching_source())

    assert installer.pack_install_identity(generation) == (
        _SHA[:8],
        "https://github.com/vetcoders/vibecrafted",
        "pack-provenance",
    )


def test_pack_identity_keeps_sha_when_source_provenance_disagrees(
    tmp_path: Path,
) -> None:
    generation = tmp_path / "generation"
    _write_pack(
        generation,
        source={
            "schema": installer._SOURCE_PROVENANCE_SCHEMA,
            "owner_repo": "someone/else",
            "source_revision": _SHA,
        },
    )

    assert installer.pack_install_identity(generation) == (
        _SHA[:8],
        "",
        "pack-provenance",
    )


def test_pack_identity_rejects_untrusted_revision(tmp_path: Path) -> None:
    generation = tmp_path / "generation"
    _write_pack(generation, revisions={"vibecrafted": "not-a-sha"})

    assert installer.pack_install_identity(generation) == ("unknown", "", "")


def test_pack_identity_missing_pack_is_unknown(tmp_path: Path) -> None:
    assert installer.pack_install_identity(tmp_path / "absent") == (
        "unknown",
        "",
        "",
    )


def test_old_install_state_without_origin_loads_blank(tmp_path: Path) -> None:
    store = tmp_path / "store"
    store.mkdir()
    (store / installer.STATE_FILE).write_text(
        json.dumps({"repo_commit": "abcdef12", "repo_url": "git@example:repo.git"}),
        encoding="utf-8",
    )

    loaded = installer.InstallState.load(store)

    assert loaded.repo_commit == "abcdef12"
    assert loaded.repo_url == "git@example:repo.git"
    assert loaded.repo_origin == ""


def test_pack_projection_writes_provenance_into_install_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    real_home = Path(os.environ.get("HOME", "")).resolve()
    real_state = real_home / ".vibecrafted" / installer.STATE_FILE
    real_stamp = real_state.stat().st_mtime_ns if real_state.exists() else None
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("VIBECRAFTED_HOME", str(home / ".vibecrafted"))
    monkeypatch.setenv("VIBECRAFTED_LAUNCHER_BIN", str(home / "bin"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.delenv("PYTHONPATH", raising=False)

    sha = "deadbeef" * 5
    generation = tmp_path / "generation"
    skill = generation / "vibecrafted-core/vibecrafted_core/skills/vc-demo"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("# demo\n", encoding="utf-8")
    x9eval_skill = skill.parent / "x9eval"
    x9eval_skill.mkdir()
    (x9eval_skill / "SKILL.md").write_text("# x9eval\n", encoding="utf-8")
    x9run_skill = skill.parent / "x9run"
    x9run_skill.mkdir()
    (x9run_skill / "SKILL.md").write_text("# x9run\n", encoding="utf-8")
    _write_pack(generation, sha=sha, source=_matching_source(sha))

    def stage_file(path: Path, content: str, mode: int = 0o644) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        path.chmod(mode)

    def stage_symlink(path: Path, target: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.is_symlink() or path.exists():
            path.unlink()
        path.symlink_to(target)

    runtime_home = tmp_path / "runtime"
    runtime_home.mkdir()
    installer._install_runtime_agent_projections(
        generation,
        version="4.3.1",
        runtime_home=runtime_home,
        receipt={},
        stage_file=stage_file,
        stage_symlink=stage_symlink,
    )

    state_path = home / ".vibecrafted" / installer.STATE_FILE
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["repo_commit"] == sha[:8]
    assert state["repo_url"] == "https://github.com/vetcoders/vibecrafted"
    assert state["repo_origin"] == "pack-provenance"
    loaded = installer.InstallState.load(state_path.parent)
    assert loaded.repo_commit == sha[:8]
    assert loaded.repo_origin == "pack-provenance"
    assert "x9eval" in state["skills"]
    assert "x9run" in state["skills"]
    for runtime in ("agents", "claude", "codex"):
        assert (home / f".{runtime}" / "skills/x9eval").resolve() == x9eval_skill
        assert (home / f".{runtime}" / "skills/x9run").resolve() == x9run_skill
    assert state_path.is_relative_to(home)
    start_here = (home / ".vibecrafted" / installer.START_HERE_FILE).read_text(
        encoding="utf-8"
    )
    assert "Framework version: 4.3.1" in start_here
    assert "vc-observe <agent> --run-id <id> --tail 25" in start_here
    if real_stamp is None:
        assert not real_state.exists()
    else:
        assert real_state.stat().st_mtime_ns == real_stamp


def test_pack_identity_confirms_url_for_loctree_home(tmp_path: Path) -> None:
    generation = tmp_path / "generation"
    source = _matching_source()
    source["owner_repo"] = "Loctree/vibecrafted"
    _write_pack(generation, source=source)

    assert installer.pack_install_identity(generation) == (
        _SHA[:8],
        "https://github.com/Loctree/vibecrafted",
        "pack-provenance",
    )


@pytest.mark.skipif(sys.platform == "win32", reason="exercises the POSIX PATH shim")
def test_pack_launcher_runs_x9eval_from_its_skill_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = Path(__file__).resolve().parents[2]
    core = root / "vibecrafted-core"
    runtime_home = tmp_path / "runtime"
    generation = runtime_home / "releases/demo"
    bin_dir = generation / "bin"
    subprocess.run(
        [
            sys.executable,
            str(root / "scripts/render-python-entrypoint-launchers.py"),
            "--pyproject",
            str(core / "pyproject.toml"),
            "--bin-dir",
            str(bin_dir),
        ],
        check=True,
    )
    (bin_dir / "python3").symlink_to(sys.executable)
    assert "x9eval" in installer._runtime_published_launcher_names(bin_dir)
    assert "x9run" in installer._runtime_published_launcher_names(bin_dir)
    assert installer._runtime_launcher_public_name("x12eval") is None
    public_bin = tmp_path / "launcher-bin"
    public_bin.mkdir()
    for name in ("x9eval", "x9run"):
        public = public_bin / name
        public.write_text(
            installer._runtime_launcher_body(
                generation=generation,
                config_home=tmp_path / "config",
                crafted_home=tmp_path / "state",
                runtime_home=runtime_home,
                frame_config=tmp_path / "frame",
                executable=bin_dir / name,
            ),
            encoding="utf-8",
        )
        public.chmod(0o755)
    caps = tmp_path / "caps.json"
    caps.write_text('{"providers":{"grok":{"available":true}}}', encoding="utf-8")
    monkeypatch.setenv("PATH", f"{public_bin}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("PYTHONPATH", str(core))
    monkeypatch.setenv("X9_RUNNER", sys.executable)
    monkeypatch.setenv("X9RUN_CAPABILITIES_FILE", str(caps))
    monkeypatch.delenv("X9RUN_CONFIG", raising=False)
    monkeypatch.delenv("X9EVAL_CONFIG", raising=False)
    monkeypatch.delenv("MANIFEST_PATH", raising=False)

    # Classic pre-27.11 x9eval launcher
    classic = subprocess.run(
        ["x9eval", "--claude-only", "-p", "check", "--dry-run"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert classic.returncode == 0, classic.stderr
    assert classic.stdout.count("[dry-run]") == 3

    # Config-driven TOML wave launcher under x9run
    wave_res = subprocess.run(
        ["x9run", "wave", "grok:grok-4.7:xhigh", "-p", "check", "--dry-run"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert wave_res.returncode == 0, wave_res.stderr
    default_config = core / "vibecrafted_core/skills/x9run/config.default.toml"
    assert f"Config: {default_config}" in wave_res.stdout
    assert "grok-4.7 (unverified)" in wave_res.stdout

    provenance = installer.load_skill_provenance(default_config.parent.parent)
    x9run_proof = provenance["x9run"]
    assert (
        installer._git_blob_id(default_config.read_bytes())
        in x9run_proof.files["config.default.toml"]
    )
    x9eval_launcher = core / "vibecrafted_core/skills/x9eval/scripts/x9eval"
    assert (
        installer._git_blob_id(x9eval_launcher.read_bytes())
        in provenance["x9eval"].files["scripts/x9eval"]
    )
