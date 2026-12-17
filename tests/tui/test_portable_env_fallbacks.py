from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

from tests._apple_trust_fixture import doubled_products_source

REPO_ROOT = Path(__file__).resolve().parents[2]
FOUNDATIONS_SCRIPT = REPO_ROOT / "scripts" / "install-foundations.sh"
BASE_PATH = "/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin"


def _pinned_frame_version() -> str:
    components = json.loads(
        (REPO_ROOT / "config" / "source-components.json").read_text(encoding="utf-8")
    )
    return str(components["components"]["vc-frame"]["version"])


def _write_fake_command(bin_dir: Path, name: str, body: str | None = None) -> None:
    bin_dir.mkdir(parents=True, exist_ok=True)
    script = bin_dir / name
    script.write_text(
        body
        or "#!/usr/bin/env bash\n"
        'case "${1:-}" in --version|--help) exit 0 ;; *) exit 0 ;; esac\n',
        encoding="utf-8",
    )
    script.chmod(0o755)


def test_install_foundations_check_falls_back_to_home_without_vibecrafted_root(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    home.mkdir()

    env = os.environ.copy()
    env["HOME"] = str(home)
    # This test's world has NO loctree anywhere; a host with brew-installed
    # loct in /opt/homebrew/bin must not satisfy the suite probe.
    env["PATH"] = "/usr/bin:/bin:/usr/sbin:/sbin"
    env.pop("VIBECRAFTED_ROOT", None)
    env.pop("VIBECRAFTED_HOME", None)
    env.pop("VIBECRAFTED_BIN", None)

    result = subprocess.run(
        ["bash", str(FOUNDATIONS_SCRIPT), "--check"],
        cwd=REPO_ROOT,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )

    # G2: the banner naming both bins is stderr; plan lines stay on stdout.
    assert str(home / ".local" / "share" / "vibecrafted" / "bin") in result.stderr
    assert str(home / ".local" / "bin") in result.stderr
    assert (
        "Would install Loctree from npm: npm install -g @loctree/loctree"
        in result.stdout
    )
    assert "Would install AICX from npm: npm install -g @loctree/aicx" in result.stdout


def test_install_foundations_default_treats_agent_cli_bootstrap_as_best_effort(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    fake_bin = tmp_path / "fake-bin"
    prefix = tmp_path / "prefix"
    home.mkdir()

    for command in (
        "loct",
        "loctree",
        "loctree-mcp",
        # aicx_ready probes BOTH binaries; without a fake `aicx` the aicx leg
        # (a channel foundation, hard-fail by default) turns red on hosts
        # without a real aicx on BASE_PATH and hides this test's actual
        # subject: the best-effort agents leg.
        "aicx",
        "aicx-mcp",
        "node",
    ):
        _write_fake_command(fake_bin, command)
    # The S2 resolver admits a PATH vc-frame by its --version and install-foundations.sh
    # skips upgrading when it matches the version pinned in config/source-components.json.
    # Off macOS that is the whole proof, so a pinned-version fake keeps this test off
    # the network (macOS also demands the Developer ID signature a fake cannot carry).
    _write_fake_command(
        fake_bin,
        "vc-frame",
        "#!/usr/bin/env bash\n"
        f'[[ "${{1:-}}" == "--version" ]] && echo "vc-frame {_pinned_frame_version()}"\n'
        "exit 0\n",
    )
    _write_fake_command(
        fake_bin,
        "npm",
        "#!/usr/bin/env bash\n"
        'if [[ "${1:-}" == "install" ]]; then exit 1; fi\n'
        "exit 0\n",
    )

    env = os.environ.copy()
    env["HOME"] = str(home)
    env["PATH"] = f"{fake_bin}{os.pathsep}{BASE_PATH}"
    # Trust the fixture vc-frame on macOS too so this test stays offline and
    # isolates the best-effort agents leg instead of hitting GitHub Releases.
    trusted_source = doubled_products_source(
        tmp_path / "trusted-source", trusted=[fake_bin / "vc-frame"]
    )
    env["VIBECRAFTED_SOURCE"] = str(trusted_source)
    # Keep the operator's real cockpit config out of the sandbox so the
    # vc-frame gate result is deterministic on every host, and forbid network fetch.
    env["XDG_CONFIG_HOME"] = str(tmp_path / "xdg")
    env["VCFRAME_RELEASE_BASE"] = f"file://{tmp_path / 'no-vcframe-release'}"
    env.pop("VIBECRAFTED_ROOT", None)
    env.pop("VIBECRAFTED_HOME", None)

    result = subprocess.run(
        ["bash", str(FOUNDATIONS_SCRIPT), "--prefix", str(prefix)],
        cwd=REPO_ROOT,
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )

    combined = result.stdout + result.stderr
    # The agents leg stays best-effort: its failure is the warn line below,
    # never the exit code. (vc-frame has a public channel since 09649c28: a
    # real run provisions or admits it, and the cockpit check is --check only.)
    assert result.returncode == 0, combined
    assert (
        "agent CLIs incomplete — optional, install later: vibecrafted doctor"
        in combined
    )


def test_install_foundations_explicit_agents_target_fails_when_bootstrap_fails(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    fake_bin = tmp_path / "fake-bin"
    prefix = tmp_path / "prefix"
    home.mkdir()

    _write_fake_command(fake_bin, "node")
    _write_fake_command(
        fake_bin,
        "npm",
        "#!/usr/bin/env bash\n"
        'if [[ "${1:-}" == "install" ]]; then exit 1; fi\n'
        "exit 0\n",
    )

    env = os.environ.copy()
    env["HOME"] = str(home)
    env["PATH"] = f"{fake_bin}{os.pathsep}{BASE_PATH}"
    env.pop("VIBECRAFTED_ROOT", None)
    env.pop("VIBECRAFTED_HOME", None)

    result = subprocess.run(
        ["bash", str(FOUNDATIONS_SCRIPT), "--prefix", str(prefix), "agents"],
        cwd=REPO_ROOT,
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 1
    # G2: warnings, including this summary, are stderr.
    assert "Agent CLIs:" in result.stderr
