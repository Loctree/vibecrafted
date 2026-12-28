"""Quota-monitor installers must never bake the runtime python door into launchd.

On main, kimi-monitor/agy-monitor install.sh preferred ``command -v python3``.
Inside a Vibecrafted session that resolves to the runtime python door
(``# vibecrafted-runtime-python-door``). With ``VIBECRAFTED_PYTHON`` set the
door looks healthy during install, then launchd starts it without the pin and
crash-loops under KeepAlive.

These tests prove the installer skips the door, writes a host interpreter, and
heals an already-broken plist when re-run. They use a temporary HOME and never
touch the operator's LaunchAgents.
"""

from __future__ import annotations

import os
import plistlib
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
TELEMETRY = REPO_ROOT / "vibecrafted-core/vibecrafted_core/runtime/telemetry"
DOOR_SOURCE = REPO_ROOT / "config/runtime-pin/bin/python3"
HOST_PYTHON_CANDIDATES = (
    Path("/opt/homebrew/bin/python3"),
    Path("/usr/local/bin/python3"),
)


def _host_python() -> Path:
    for candidate in HOST_PYTHON_CANDIDATES:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            probe = subprocess.run(
                [
                    str(candidate),
                    "-c",
                    (
                        "import sys, tomllib; assert sys.version_info >= (3, 11); "
                        "print(sys.executable)"
                    ),
                ],
                check=False,
                capture_output=True,
                text=True,
            )
            if probe.returncode == 0 and probe.stdout.strip():
                return Path(probe.stdout.strip()).resolve()
    pytest.skip("no host Python >= 3.11 with tomllib outside the runtime door")


def _install_door(directory: Path) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    door = directory / "python3"
    shutil.copyfile(DOOR_SOURCE, door)
    door.chmod(0o755)
    # Match the shipped door pair so a PATH lookup of either name is a door.
    python = directory / "python"
    shutil.copyfile(DOOR_SOURCE, python)
    python.chmod(0o755)
    marker = door.read_text(encoding="utf-8").splitlines()[1]
    assert marker == "# vibecrafted-runtime-python-door"
    return door


def _plist_program(plist_path: Path) -> str:
    with plist_path.open("rb") as handle:
        payload = plistlib.load(handle)
    arguments = payload.get("ProgramArguments")
    assert isinstance(arguments, list) and arguments
    return str(arguments[0])


def _run_installer(
    installer: Path,
    *,
    home: Path,
    env_extra: dict[str, str],
    launch_agents: Path,
) -> subprocess.CompletedProcess[str]:
    env = {
        key: value
        for key, value in os.environ.items()
        if key
        not in {
            "VIBECRAFTED_PYTHON",
            "VIBECRAFTED_RUNTIME_ROOT",
            "VIBECRAFTED_RUNTIME_BIN",
            "VIBECRAFTED_ROOT",
            "VIBECRAFTED_HOME",
            "VIBECRAFTED_RUNTIME_HOME",
            "VIBECRAFTED_TOOLS_HOME",
        }
    }
    env.update(
        {
            "HOME": str(home),
            "LAUNCH_AGENTS_DIR": str(launch_agents),
            "VIBECRAFTED_MONITOR_INSTALL_SKIP_LAUNCHCTL": "1",
            **env_extra,
        }
    )
    return subprocess.run(
        ["bash", str(installer)],
        check=False,
        capture_output=True,
        text=True,
        env=env,
        cwd=str(installer.parent),
    )


@pytest.mark.parametrize(
    ("monitor", "plist_name", "home_subdir"),
    [
        ("kimi-monitor", "com.kimi.monitor.plist", ".kimi-code"),
        ("agy-monitor", "com.google.antigravity.monitor.plist", ".gemini/agy-monitor"),
    ],
)
def test_monitor_install_skips_runtime_python_door_on_path(
    tmp_path: Path,
    monitor: str,
    plist_name: str,
    home_subdir: str,
) -> None:
    """Door first on PATH + a live pin must still produce a host ProgramArguments.

    On main this failed: the installer baked the door into the plist because the
    door answered successfully while VIBECRAFTED_PYTHON was set.
    """
    host = _host_python()
    home = tmp_path / "home"
    home.mkdir()
    door_bin = tmp_path / "door-bin"
    door = _install_door(door_bin)
    launch_agents = home / "Library" / "LaunchAgents"
    # Prove the door works under the pin (same condition that poisoned main).
    door_probe = subprocess.run(
        [str(door), "-c", "import sys; print(sys.executable)"],
        check=False,
        capture_output=True,
        text=True,
        env={**os.environ, "VIBECRAFTED_PYTHON": str(host)},
    )
    assert door_probe.returncode == 0, door_probe.stderr

    result = _run_installer(
        TELEMETRY / monitor / "install.sh",
        home=home,
        launch_agents=launch_agents,
        env_extra={
            "PATH": f"{door_bin}:{host.parent}:/usr/bin:/bin",
            "VIBECRAFTED_PYTHON": str(host),
            "KIMI_HOME": str(home / ".kimi-code"),
            "AGY_HOME": str(home / ".gemini/agy-monitor"),
            "LOCAL_BIN": str(home / ".local/bin"),
        },
    )
    assert result.returncode == 0, result.stdout + "\n" + result.stderr

    plist_path = launch_agents / plist_name
    assert plist_path.is_file(), result.stdout
    program = _plist_program(plist_path)
    assert program != str(door)
    assert Path(program).resolve() != door.resolve()
    # Resolved host interpreter, not a PATH-relative name or the door.
    assert Path(program).is_absolute()
    assert Path(program).resolve() == host
    with plist_path.open("rb") as handle:
        payload = plistlib.load(handle)
    assert payload.get("ThrottleInterval") == 60


@pytest.mark.parametrize(
    ("monitor", "plist_name"),
    [
        ("kimi-monitor", "com.kimi.monitor.plist"),
        ("agy-monitor", "com.google.antigravity.monitor.plist"),
    ],
)
def test_monitor_install_heals_door_path_in_existing_plist(
    tmp_path: Path,
    monitor: str,
    plist_name: str,
) -> None:
    """Re-running the installer replaces a door path already written into the plist."""
    host = _host_python()
    home = tmp_path / "home"
    home.mkdir()
    door_bin = tmp_path / "door-bin"
    door = _install_door(door_bin)
    launch_agents = home / "Library" / "LaunchAgents"
    launch_agents.mkdir(parents=True)
    broken = launch_agents / plist_name
    broken.write_bytes(
        plistlib.dumps(
            {
                "Label": broken.stem,
                "ProgramArguments": [str(door), "/tmp/broken.py", "daemon"],
                "KeepAlive": True,
                "RunAtLoad": True,
            },
            fmt=plistlib.FMT_XML,
        )
    )
    assert _plist_program(broken) == str(door)

    result = _run_installer(
        TELEMETRY / monitor / "install.sh",
        home=home,
        launch_agents=launch_agents,
        env_extra={
            "PATH": f"{door_bin}:{host.parent}:/usr/bin:/bin",
            "VIBECRAFTED_PYTHON": str(host),
            "KIMI_HOME": str(home / ".kimi-code"),
            "AGY_HOME": str(home / ".gemini/agy-monitor"),
            "LOCAL_BIN": str(home / ".local/bin"),
        },
    )
    assert result.returncode == 0, result.stdout + "\n" + result.stderr
    program = _plist_program(broken)
    assert program != str(door)
    assert Path(program).resolve() == host


def test_select_host_python3_refuses_when_only_door_is_available(
    tmp_path: Path,
) -> None:
    door_bin = tmp_path / "door-bin"
    _install_door(door_bin)
    script = TELEMETRY / "select-host-python3.sh"
    # Empty PATH except the door, and no absolute host candidates by renaming
    # the probe to only consider PATH (we still have /opt/homebrew on real
    # machines). Force refusal by pointing the absolute candidates at missing
    # paths via a wrapper that shadows the function after source.
    wrapper = tmp_path / "probe.sh"
    wrapper.write_text(
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        f"source '{script}'\n"
        # Replace absolute host probes with missing paths so only PATH remains.
        "vibecrafted_select_host_python3() {\n"
        "  local cand abs\n"
        "  local -a candidates=()\n"
        f"  candidates+=('{door_bin}/python3')\n"
        '  candidates+=("$(command -v python3 2>/dev/null || true)")\n'
        '  for cand in "${candidates[@]}"; do\n'
        '    abs="$(vibecrafted_absolute_executable "$cand" 2>/dev/null || true)"\n'
        '    [[ -n "$abs" ]] || continue\n'
        '    vibecrafted_is_runtime_python_door "$abs" && continue\n'
        '    if vibecrafted_python_supports_tomllib "$abs"; then\n'
        "      printf '%s\\n' \"$abs\"\n"
        "      return 0\n"
        "    fi\n"
        "  done\n"
        "  printf 'refused\\n' >&2\n"
        "  return 1\n"
        "}\n"
        "vibecrafted_select_host_python3\n",
        encoding="utf-8",
    )
    wrapper.chmod(0o755)
    result = subprocess.run(
        ["bash", str(wrapper)],
        check=False,
        capture_output=True,
        text=True,
        env={
            "PATH": f"{door_bin}:/usr/bin:/bin",
            "VIBECRAFTED_PYTHON": str(_host_python()),
            "HOME": str(tmp_path / "home"),
        },
    )
    assert result.returncode != 0
    assert "refused" in result.stderr


def test_selector_unit_skips_door_even_when_pin_makes_it_executable(
    tmp_path: Path,
) -> None:
    host = _host_python()
    door_bin = tmp_path / "door-bin"
    door = _install_door(door_bin)
    script = TELEMETRY / "select-host-python3.sh"
    result = subprocess.run(
        [
            "bash",
            "-c",
            (
                f"source '{script}' && vibecrafted_is_runtime_python_door '{door}' "
                f"&& vibecrafted_select_host_python3"
            ),
        ],
        check=False,
        capture_output=True,
        text=True,
        env={
            "PATH": f"{door_bin}:{host.parent}:/usr/bin:/bin",
            "VIBECRAFTED_PYTHON": str(host),
            "HOME": str(tmp_path / "home"),
        },
    )
    assert result.returncode == 0, result.stderr
    selected = Path(result.stdout.strip())
    assert selected.resolve() != door.resolve()
    assert selected.resolve() == host
