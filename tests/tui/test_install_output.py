"""Public installer presentation; only publication/dependency commands are doubles."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

from tests.tui.test_install_bootstrap import (
    _fixture_tree_record,
    _supplied_pack_env,
    _supplied_pack_fixture,
    _write_distribution_manifest_stub,
    _write_executable,
    _write_v2_archive,
)
from tests.tui.test_install_macos_cold import _cold_fixture, _run_cold

ROOT = Path(__file__).resolve().parents[2]
# Test-only baseline falsification; there is no production output bypass.
BOOTSTRAP = Path(
    os.environ.get("VC_TEST_INSTALL_OUTPUT_BOOTSTRAP", ROOT / "install.sh")
)


def _fixture(tmp_path: Path, *, status: int = 0, body: str = ""):
    fixture = _supplied_pack_fixture(tmp_path)
    source = tmp_path / "source"
    (source / "VERSION").write_text("9.9.9-test\n")
    _write_executable(
        source / "scripts/install-runtime-pack.sh",
        "#!/bin/bash\n"
        "printf 'hdiutil: deprecated boundary diagnostic\\n' >&2\n"
        'printf \'{"schema":"vibecrafted.runtime-install-result.v1","status":"installed"}\\n\'\n'
        + body
        + (
            "printf 'RuntimeError: publication refused by fixture\\n' >&2\n"
            if status
            else ""
        )
        + f"exit {status}\n",
    )
    _write_executable(
        source / "scripts/install-foundations.sh",
        "#!/bin/bash\nprintf '\\033[36mFOUNDATIONS_PRIVATE_DETAIL\\033[0m\\n'\n",
    )
    _write_distribution_manifest_stub(source)
    _write_v2_archive(source, fixture["archive"], "vibecrafted-main")
    env = _supplied_pack_env(tmp_path, fixture)
    env.pop("VERBOSE", None)
    env["TEST_PYTHON"] = sys.executable
    env["TEST_SOURCE_ROOT"] = str(ROOT)
    command = [
        "bash",
        str(BOOTSTRAP),
        "--yes",
        "--archive-file",
        str(fixture["archive"]),
        "--runtime-pack-file",
        str(fixture["pack"]),
        "install",
    ]
    return fixture, env, command


def _run(command, env, **kwargs):
    return subprocess.run(
        command,
        env=env,
        stdin=subprocess.DEVNULL,
        text=True,
        timeout=30,
        check=False,
        **kwargs,
    )


def test_default_public_output_is_factual_progress_with_private_complete_log(tmp_path):
    fixture, env, command = _fixture(tmp_path)
    result = _run(command, env, capture_output=True)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "[1/3] Download and verify" in result.stdout
    assert "[2/3] Install Vibecrafted and command-line tools" in result.stdout
    assert "[3/3] Complete" in result.stdout
    assert "Installed Vibecrafted 9.9.9-test" in result.stdout
    assert "Start: vibecrafted" in result.stdout
    assert result.stderr == ""
    assert "runtime-install-result" not in result.stdout
    assert "hdiutil:" not in result.stdout
    assert "FOUNDATIONS_PRIVATE_DETAIL" not in result.stdout
    assert "\x1b" not in result.stdout and "\r" not in result.stdout
    log = fixture["home"] / ".vibecrafted/install.log"
    assert stat.S_IMODE(log.stat().st_mode) == 0o600
    detail = log.read_text()
    assert "hdiutil: deprecated boundary diagnostic" in detail
    assert "runtime-install-result" in detail
    assert "FOUNDATIONS_PRIVATE_DETAIL" in detail
    assert "Verified vibecrafted 9.9.9-test candidate" in detail


def test_failure_keeps_exit_and_full_diagnostics_without_raw_console_dump(tmp_path):
    fixture, env, command = _fixture(
        tmp_path,
        status=23,
        body="printf 'Traceback: complete private diagnostic\\n  internal frame\\n' >&2\n",
    )
    result = _run(command, env, capture_output=True)
    assert result.returncode == 23
    combined = result.stdout + result.stderr
    assert combined.count("Installation stopped at:") == 1
    assert "exit 23" in result.stderr
    assert "publication refused by fixture" in result.stderr
    assert "Next:" in result.stderr and "install.log" in result.stderr
    assert "Installed Vibecrafted" not in combined
    assert "Traceback:" not in combined
    assert "runtime-install-result" not in combined
    log = fixture["home"] / ".vibecrafted/install.log"
    assert "Traceback: complete private diagnostic\n" in log.read_text()
    assert "internal frame" in log.read_text()


def test_redirected_combined_failure_has_one_block_and_no_terminal_sequences(tmp_path):
    _, env, command = _fixture(tmp_path, status=7)
    output = tmp_path / "redirected.txt"
    with output.open("w") as stream:
        result = _run(command, env, stdout=stream, stderr=subprocess.STDOUT)
    text = output.read_text()
    assert result.returncode == 7
    assert text.count("Installation stopped at:") == 1
    assert text.count("publication refused by fixture") == 1
    assert "\x1b" not in text and "\r" not in text
    assert "runtime-install-result" not in text


@pytest.mark.parametrize("status", [130, 143])
def test_interruption_never_claims_that_publication_was_rolled_back(tmp_path, status):
    marker = tmp_path / "published"
    _, env, command = _fixture(
        tmp_path,
        status=status,
        body=f"printf applied > {str(marker)!r}\n",
    )
    result = _run(command, env, capture_output=True)
    assert result.returncode == status
    assert marker.read_text() == "applied"
    text = result.stdout + result.stderr
    assert "completed steps may remain" in text
    assert "nothing was published" not in text
    assert "rolled back" not in text
    assert "Installed Vibecrafted" not in text


def test_private_log_redacts_credentials_without_discarding_diagnostics(tmp_path):
    fixture, env, command = _fixture(
        tmp_path,
        status=9,
        body="""printf 'diagnostic before credentials\\n'
printf '%s\\n' "$VC_TEST_API_TOKEN"
printf 'Authorization: Bearer unrelated-header-secret\\n' >&2
printf 'API_TOKEN=unrelated-variable-secret\\n' >&2
printf 'download https://user:url-password@release.invalid/file?access_token=query-secret&x=1\\n'
printf '%s\\n' 'command --password flag-secret'
printf '%s\\n' '{"api_key":"json-secret","detail":"useful context"}'
printf '%s\\n' '{"metadata":false}'
printf '%s\\n' '-----BEGIN PRIVATE KEY-----' 'private-key-material' '-----END PRIVATE KEY-----'
printf 'diagnostic after credentials\\n'
""",
    )
    env["VC_TEST_API_TOKEN"] = "environment-secret-sentinel"
    env["TOKENIZERS_PARALLELISM"] = "false"
    result = _run(command, env, capture_output=True)
    log = (fixture["home"] / ".vibecrafted/install.log").read_text()
    combined = log + result.stdout + result.stderr
    for secret in (
        "environment-secret-sentinel",
        "unrelated-header-secret",
        "unrelated-variable-secret",
        "url-password",
        "query-secret",
        "flag-secret",
        "json-secret",
        "private-key-material",
    ):
        assert secret not in combined
    assert "diagnostic before credentials" in log
    assert "diagnostic after credentials" in log
    assert "useful context" in log
    assert '{"metadata":false}' in log
    assert "[redacted]" in log


def test_signal_before_handoff_reports_interruption_without_publication_claim(tmp_path):
    fixture, env, command = _fixture(tmp_path)
    source = tmp_path / "source"
    marker = tmp_path / "stage-entered"
    _write_distribution_manifest_stub(source, stage_marker=marker)
    helper = source / "scripts/distribution_manifest.py"
    helper.write_text(
        helper.read_text().replace(
            "source = Path(", "import time\ntime.sleep(30)\nsource = Path("
        )
    )
    provenance = source / "source-provenance.json"
    record = json.loads(provenance.read_text())
    record["payload"] = _fixture_tree_record(source)
    provenance.write_text(
        json.dumps(record, ensure_ascii=True, sort_keys=True, indent=2) + "\n"
    )
    _write_v2_archive(source, fixture["archive"], "vibecrafted-main")
    # This group contains only this fabricated bootstrap and its fixture children.
    process = subprocess.Popen(
        command,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        deadline = time.monotonic() + 15
        while (
            not marker.exists()
            and process.poll() is None
            and time.monotonic() < deadline
        ):
            time.sleep(0.02)
        assert marker.exists(), "authenticated candidate stage was not reached"
        os.killpg(process.pid, signal.SIGINT)
        stdout, stderr = process.communicate(timeout=10)
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
            process.communicate()
    assert process.returncode == 130
    assert "completed steps may remain" in stderr
    assert "nothing was published" not in stdout + stderr
    assert "Installed Vibecrafted" not in stdout + stderr


@pytest.mark.parametrize("link", ["symlink", "hardlink"])
def test_log_collision_preserves_foreign_file_and_refuses_before_handoff(
    tmp_path, link
):
    fixture, env, command = _fixture(tmp_path)
    home = fixture["home"] / ".vibecrafted"
    home.mkdir()
    foreign = tmp_path / "foreign"
    foreign.write_text("preserve foreign bytes\n")
    log = home / "install.log"
    if link == "symlink":
        log.symlink_to(foreign)
    else:
        os.link(foreign, log)
    before = foreign.stat().st_mode
    result = _run(command, env, capture_output=True)
    assert result.returncode != 0
    assert foreign.read_text() == "preserve foreign bytes\n"
    assert foreign.stat().st_mode == before
    assert "Installed Vibecrafted" not in result.stdout


def test_retries_append_attempts_instead_of_erasing_previous_diagnostics(tmp_path):
    fixture, env, command = _fixture(tmp_path)
    first = _run(command, env, capture_output=True)
    log = fixture["home"] / ".vibecrafted/install.log"
    before = log.read_text()
    second = _run(command, env, capture_output=True)
    assert first.returncode == second.returncode == 0
    assert log.read_text().startswith(before)
    assert log.read_text().count("begin ·") == 2
    assert log.read_text().count("end · exit=0") == 2


def test_compact_child_cooperates_with_existing_bootstrap_log(tmp_path):
    fixture, env, command = _fixture(
        tmp_path,
        body=""""$TEST_PYTHON" - "$TEST_SOURCE_ROOT" <<'PY_COMPACT'
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from scripts import vetcoders_install as installer
with installer.compact_logging(Path.home() / ".vibecrafted/install.log") as output:
    print("INNER_COMPACT_DETAIL")
    output.write("inner checkpoint\\n")
PY_COMPACT
""",
    )
    result = _run(command, env, capture_output=True)
    assert result.returncode == 0, result.stdout + result.stderr
    text = (fixture["home"] / ".vibecrafted/install.log").read_text()
    assert "begin ·" in text and "Verified vibecrafted" in text
    assert "INNER_COMPACT_DETAIL" in text and "inner checkpoint" in text
    assert "INNER_COMPACT_DETAIL" not in result.stdout


@pytest.mark.parametrize("status", [0, 23])
def test_detached_descendant_can_write_after_foreground_completion(tmp_path, status):
    worker = tmp_path / "background.py"
    worker.write_text("""import os
import sys
import time
from pathlib import Path
root = Path(sys.argv[1])
(root / "pid").write_text(str(os.getpid()))
while not (root / "release").exists():
    time.sleep(0.01)
assert os.fstat(1).st_nlink == 0
assert os.fstat(1).st_mode & 0o777 == 0o600
print("background stdout after installer completion", flush=True)
os.write(2, b"background stderr after installer completion\\n")
(root / "wrote").write_text("both inherited streams remain writable")
time.sleep(30)
""")
    _, env, command = _fixture(
        tmp_path,
        status=status,
        body='"$TEST_PYTHON" "$TEST_BACKGROUND_SCRIPT" "$TEST_BACKGROUND_ROOT" &\n',
    )
    env["TEST_BACKGROUND_SCRIPT"] = str(worker)
    env["TEST_BACKGROUND_ROOT"] = str(tmp_path)
    pid = None
    try:
        result = _run(command, env, capture_output=True)
        assert result.returncode == status, result.stdout + result.stderr
        deadline = time.monotonic() + 5
        while not (tmp_path / "pid").exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        pid = int((tmp_path / "pid").read_text())
        (tmp_path / "release").touch()
        while not (tmp_path / "wrote").exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert (
            tmp_path / "wrote"
        ).read_text() == "both inherited streams remain writable"
        os.kill(pid, 0)
    finally:
        if pid is None and (tmp_path / "pid").exists():
            pid = int((tmp_path / "pid").read_text())
        if pid is not None:
            try:
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                pass


def test_occupied_descriptor_numbers_do_not_refuse_a_valid_install(tmp_path):
    _, env, command = _fixture(tmp_path)
    result = _run(
        [
            "bash",
            "-c",
            'exec 20>/dev/null 21>/dev/null 22>/dev/null 195>/dev/null 196>/dev/null 197>/dev/null; exec "$@"',
            "fixture",
            *command,
        ],
        env,
        capture_output=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Installed Vibecrafted" in result.stdout


def test_cold_mac_failure_keeps_its_authenticated_interpreter_until_diagnostics(
    tmp_path,
):
    # The pack owner fails after the App interpreter was authenticated and
    # used; diagnostics must still run on it before the bootstrap cleans up.
    install, _, env = _cold_fixture(tmp_path, damage="publish")
    result = _run_cold(install, env)
    assert result.returncode != 0
    assert "Installation stopped at" in result.stderr
    assert "No such file or directory" not in result.stderr
    assert (
        "fixture pack publication refused"
        in (Path(env["VIBECRAFTED_HOME"]) / "install.log").read_text()
    )
    assert not list(Path(env["TMPDIR"]).glob("vibecrafted-bootstrap.*"))


def _preference_conflict_fixture(tmp_path: Path):
    fixture = _supplied_pack_fixture(tmp_path)
    source = tmp_path / "source"
    (source / "VERSION").write_text("9.9.9-test\n")
    state_file = tmp_path / "pack-calls.log"
    _write_executable(
        source / "scripts/install-runtime-pack.sh",
        "#!/bin/bash\n"
        "set -euo pipefail\n"
        f"state_file={str(state_file)!r}\n"
        'printf "%s\\n" "$*" >> "$state_file"\n'
        'choice="" path="" cur="" inc=""\n'
        "while [[ $# -gt 0 ]]; do\n"
        '  case "$1" in\n'
        '    --resolve-preference) choice="$2"; shift ;;\n'
        '    --preference-path) path="$2"; shift ;;\n'
        '    --preference-current-sha256) cur="$2"; shift ;;\n'
        '    --preference-incoming-sha256) inc="$2"; shift ;;\n'
        "  esac\n"
        "  shift\n"
        "done\n"
        f"done1={str(tmp_path / 'resolved-1')!r}\n"
        f"done2={str(tmp_path / 'resolved-2')!r}\n"
        'if [[ -n "$choice" ]]; then\n'
        '  if [[ "$path" == "/tmp/fake-config/terminal-policy.toml" && "$cur" == "aaa111" && "$inc" == "bbb111" ]]; then\n'
        '    printf "%s" "$choice" > "$done1"\n'
        '  elif [[ "$path" == "/tmp/fake-config/vc-frame/config.kdl" && "$cur" == "ccc222" && "$inc" == "ddd222" ]]; then\n'
        '    printf "%s" "$choice" > "$done2"\n'
        "  else\n"
        '    printf "unexpected bound preference retry: %s %s %s %s\\n" "$choice" "$path" "$cur" "$inc" >&2\n'
        "    exit 9\n"
        "  fi\n"
        "fi\n"
        'if [[ ! -f "$done1" && ! -f "$done2" ]]; then\n'
        '  printf \'{"choices":["keep-current","use-incoming"],"files":[{"current_sha256":"aaa111","incoming_sha256":"bbb111","path":"/tmp/fake-config/terminal-policy.toml","reason":"settings conflict"},{"current_sha256":"ccc222","incoming_sha256":"ddd222","path":"/tmp/fake-config/vc-frame/config.kdl","reason":"KDL settings conflict"}],"message":"Your terminal-policy.toml, config.kdl overlaps the new defaults.","previous_runtime_available":true,"schema":"vibecrafted.preference-conflict.v1","status":"conflict"}\\n\'\n'
        '  printf "Runtime preferences need a choice; resolve the reported conflict and retry Upgrade.\\n" >&2\n'
        "  exit 2\n"
        "fi\n"
        'if [[ -f "$done1" && ! -f "$done2" ]]; then\n'
        '  printf \'{"choices":["keep-current","use-incoming"],"files":[{"current_sha256":"ccc222","incoming_sha256":"ddd222","path":"/tmp/fake-config/vc-frame/config.kdl","reason":"KDL settings conflict"}],"message":"Your config.kdl overlaps the new defaults.","previous_runtime_available":true,"schema":"vibecrafted.preference-conflict.v1","status":"conflict"}\\n\'\n'
        '  printf "Runtime preferences need a choice; resolve the reported conflict and retry Upgrade.\\n" >&2\n'
        "  exit 2\n"
        "fi\n"
        'printf \'{"schema":"vibecrafted.runtime-install-result.v1","status":"installed"}\\n\'\n'
        "exit 0\n",
    )
    _write_executable(
        source / "scripts/install-foundations.sh",
        "#!/bin/bash\nexit 0\n",
    )
    _write_distribution_manifest_stub(source)
    _write_v2_archive(source, fixture["archive"], "vibecrafted-main")
    env = _supplied_pack_env(tmp_path, fixture)
    env.pop("VERBOSE", None)
    env["TEST_PYTHON"] = sys.executable
    env["TEST_SOURCE_ROOT"] = str(ROOT)
    base_command = [
        "bash",
        str(BOOTSTRAP),
        "--yes",
        "--archive-file",
        str(fixture["archive"]),
        "--runtime-pack-file",
        str(fixture["pack"]),
    ]
    return fixture, env, base_command, state_file


def test_preference_conflict_non_tty_reports_files_and_retry_hint(tmp_path):
    _, env, base_command, _ = _preference_conflict_fixture(tmp_path)
    result = _run([*base_command, "install"], env, capture_output=True)
    assert result.returncode == 2
    assert (
        "Your terminal-policy.toml, config.kdl overlaps the new defaults."
        in result.stderr
    )
    assert "/tmp/fake-config/terminal-policy.toml" in result.stderr
    assert "/tmp/fake-config/vc-frame/config.kdl" in result.stderr
    assert "--resolve-preference keep-current" in result.stderr
    assert "vibecrafted.preference-conflict.v1" not in result.stdout


def test_preference_conflict_resolve_flag_iterates_bound_retries_to_success(tmp_path):
    _, env, base_command, state_file = _preference_conflict_fixture(tmp_path)
    result = _run(
        [*base_command, "--resolve-preference", "keep-current", "install"],
        env,
        capture_output=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Installed Vibecrafted 9.9.9-test" in result.stdout
    assert (tmp_path / "resolved-1").read_text() == "keep-current"
    assert (tmp_path / "resolved-2").read_text() == "keep-current"
    calls = state_file.read_text().splitlines()
    assert len(calls) == 3


def test_preference_conflict_interactive_tty_prompt_resolves_conflicts(tmp_path):
    import pty
    import select

    _, env, base_command, _ = _preference_conflict_fixture(tmp_path)
    env.pop("CI", None)
    env.pop("VIBECRAFTED_NONINTERACTIVE", None)
    # Remove --yes so attended TTY prompt is exercised on conflict.
    command = [arg for arg in base_command if arg != "--yes"] + ["install"]
    master_fd, slave_fd = pty.openpty()
    proc = subprocess.Popen(
        command,
        env=env,
        stdin=slave_fd,
        stdout=slave_fd,
        stderr=slave_fd,
        start_new_session=True,
        close_fds=True,
    )
    os.close(slave_fd)
    collected = bytearray()
    sent_consent = False
    sent_choice = False
    deadline = time.monotonic() + 30
    try:
        while time.monotonic() < deadline:
            ready, _, _ = select.select([master_fd], [], [], 0.1)
            if ready:
                try:
                    chunk = os.read(master_fd, 4096)
                except OSError:
                    break
                if not chunk:
                    break
                collected.extend(chunk)
                text = collected.decode("utf-8", errors="replace")
                if not sent_consent and "Proceed? [y/N]" in text:
                    os.write(master_fd, b"y\n")
                    sent_consent = True
                if (
                    not sent_choice
                    and "[k]eep current / [u]se incoming / [a]bort:" in text
                ):
                    os.write(master_fd, b"k\n")
                    sent_choice = True
            elif proc.poll() is not None:
                break
        rc = proc.wait(timeout=10)
    finally:
        os.close(master_fd)
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    output = collected.decode("utf-8", errors="replace")
    assert rc == 0, output
    assert sent_choice, output
    assert "/tmp/fake-config/terminal-policy.toml" in output
    assert (tmp_path / "resolved-1").read_text() == "keep-current"
    assert (tmp_path / "resolved-2").read_text() == "keep-current"


def test_multiline_runtime_error_preserves_continuation_without_prefix(tmp_path):
    fixture, env, command = _fixture(tmp_path, status=1)
    source = tmp_path / "source"
    _write_executable(
        source / "scripts/install-runtime-pack.sh",
        "#!/bin/bash\n"
        "printf 'RuntimeError: publication stopped:\\n' >&2\n"
        "printf '  first detail line\\n' >&2\n"
        "printf '  second detail line\\n' >&2\n"
        "exit 1\n",
    )
    _write_distribution_manifest_stub(source)
    _write_v2_archive(source, fixture["archive"], "vibecrafted-main")
    result = _run(command, env, capture_output=True)
    assert result.returncode == 1
    assert "RuntimeError:" not in result.stderr
    assert (
        "publication stopped · first detail line · second detail line" in result.stderr
    )
    log = (fixture["home"] / ".vibecrafted/install.log").read_text()
    assert "RuntimeError: publication stopped:" in log
    assert "  first detail line" in log


def test_downgrade_refusal_reports_facts_neutral_wording_and_next_hint(tmp_path):
    fixture, env, command = _fixture(tmp_path, status=1)
    source = tmp_path / "source"
    _write_executable(
        source / "scripts/install-runtime-pack.sh",
        "#!/bin/bash\n"
        "printf 'RuntimeError: refusing to replace a newer active runtime with an older Runtime Pack (never downgrades installed tools):\\n' >&2\n"
        "printf '  candidate Runtime Pack 4.7.0+g11111111 was built 20261201, active generation 4.7.0+g22222222 was built 20261220\\n' >&2\n"
        "printf '  vc-frame: 22222222 -> 11111111\\n' >&2\n"
        "exit 1\n",
    )
    _write_distribution_manifest_stub(source)
    _write_v2_archive(source, fixture["archive"], "vibecrafted-main")
    result = _run(command, env, capture_output=True)
    assert result.returncode == 1
    assert "RuntimeError:" not in result.stderr
    assert "Founder's" not in result.stderr
    assert (
        "refusing to replace a newer active runtime with an older Runtime Pack"
        in result.stderr
    )
    assert (
        "candidate Runtime Pack 4.7.0+g11111111 was built 20261201, "
        "active generation 4.7.0+g22222222 was built 20261220" in result.stderr
    )
    assert "vc-frame: 22222222 -> 11111111" in result.stderr
    assert (
        "nothing was changed because your active runtime is already newer"
        in result.stderr
    )
    assert (
        "correct the reported issue, then retry the same installer."
        not in result.stderr
    )


def _run_installer_last_diagnostic(
    tmp_path: Path, attempt: str, lines: list[str]
) -> str:
    """Execute the real installer_last_diagnostic function extracted from install.sh."""
    source = BOOTSTRAP.read_text(encoding="utf-8")
    match = re.search(
        r"^installer_last_diagnostic\(\)\s*\{.*?^PY_INSTALL_DIAGNOSTIC\n\}",
        source,
        re.MULTILINE | re.DOTALL,
    )
    assert match is not None, "installer_last_diagnostic not found in install.sh"
    log_path = tmp_path / "install.log"
    log_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    script = (
        "set -euo pipefail\n"
        "bootstrap_python_usable=1\n"
        f"bootstrap_python={sys.executable!r}\n"
        f"installer_log={str(log_path)!r}\n"
        f"installer_attempt={attempt!r}\n"
        + match.group(0)
        + "\ninstaller_last_diagnostic\n"
    )
    proc = subprocess.run(
        ["bash", "-c", script],
        capture_output=True,
        text=True,
        check=True,
        timeout=10,
    )
    return proc.stdout.strip()


def test_installer_last_diagnostic_preserves_refusal_across_restore_and_handles_edge_cases(
    tmp_path: Path,
) -> None:
    attempt = "install-20261229T120000Z-4242"
    p = f"[{attempt}] "

    # 1. Plain refusal followed by successful restore logs: refusal is preserved.
    diag = _run_installer_last_diagnostic(
        tmp_path,
        attempt,
        [
            p
            + "RuntimeError: refusing to replace a newer active runtime with an older Runtime Pack · candidate Runtime Pack 4.7.0",
            p
            + "▸ Restoring previous Vibecrafted.app after failed runtime/foundation update",
            p + "Warning: restore helper noticed stale lock (error ignored)",
            p + "app-restore · status=restored",
        ],
    )
    assert diag.startswith(
        "refusing to replace a newer active runtime with an older Runtime Pack"
    )
    assert "restore helper" not in diag

    # 2. Plain refusal followed by FAILED restore: refusal is STILL preserved (not clobbered by ditto error).
    diag = _run_installer_last_diagnostic(
        tmp_path,
        attempt,
        [
            p
            + "Error: refusing to replace a newer active runtime with an older Runtime Pack",
            p
            + "▸ Restoring previous Vibecrafted.app after failed runtime/foundation update",
            p + "Error: ditto failed to restore Vibecrafted.app",
            p + "app-restore · status=failed · exit=1",
        ],
    )
    assert "refusing to replace a newer active runtime" in diag
    assert "ditto failed" not in diag

    # 3. JSON refusal followed by FAILED restore: JSON refusal reason is preserved.
    diag = _run_installer_last_diagnostic(
        tmp_path,
        attempt,
        [
            p
            + json.dumps(
                {
                    "schema": "vibecrafted.runtime-install-result.v1",
                    "status": "failed",
                    "reason": "refusing to replace a newer active runtime with an older Runtime Pack",
                }
            ),
            p
            + "▸ Restoring previous Vibecrafted.app after failed runtime/foundation update",
            p + "Error: restore failed with exit 1",
            p + "app-restore · status=failed · exit=1",
        ],
    )
    assert (
        diag == "refusing to replace a newer active runtime with an older Runtime Pack"
    )

    # 4. app-restore unavailable (prior-app-missing) must NOT clobber prior refusal despite 'unavailable'/'missing'.
    diag = _run_installer_last_diagnostic(
        tmp_path,
        attempt,
        [
            p
            + "RuntimeError: refusing to replace a newer active runtime with an older Runtime Pack",
            p + "app-restore · status=unavailable · reason=prior-app-missing",
        ],
    )
    assert "refusing to replace a newer active runtime" in diag
    assert "prior-app-missing" not in diag

    # 5. No prior diagnostic (last == "") and restore fails: restore error IS captured.
    diag = _run_installer_last_diagnostic(
        tmp_path,
        attempt,
        [
            p + "ordinary informational line",
            p
            + "▸ Restoring previous Vibecrafted.app after failed runtime/foundation update",
            p + "Error: ditto failed during rollback",
            p + "app-restore · status=failed · exit=1",
        ],
    )
    assert diag == "Error: ditto failed during rollback"

    # 6. Unrelated error AFTER app-restore sentinel exits in_restore and IS captured.
    diag = _run_installer_last_diagnostic(
        tmp_path,
        attempt,
        [
            p
            + "RuntimeError: refusing to replace a newer active runtime with an older Runtime Pack",
            p
            + "▸ Restoring previous Vibecrafted.app after failed runtime/foundation update",
            p + "Error: ignored restore sub-error",
            p + "app-restore · status=restored",
            p + "Error: post-restore sentinel failure",
        ],
    )
    assert diag == "Error: post-restore sentinel failure"


def _resign_cold_archive(tmp_path: Path, source: Path) -> None:
    server = tmp_path / "server"
    archive = server / "portable.tar.gz"
    _write_distribution_manifest_stub(source)
    _write_v2_archive(source, archive, "vibecrafted-fixture")
    subprocess.run(
        [
            "openssl",
            "dgst",
            "-sha256",
            "-sign",
            str(tmp_path / "fixture.key"),
            "-out",
            str(archive) + ".sig",
            str(archive),
        ],
        check=True,
        capture_output=True,
    )
    (server / "SHA256SUMS").write_text(
        f"{hashlib.sha256(archive.read_bytes()).hexdigest()}  {archive.name}\n",
        encoding="utf-8",
    )


def test_macos_channel_downgrade_refusal_restores_prior_app_and_reports_truthfully(
    tmp_path: Path,
) -> None:
    install, destination, env = _cold_fixture(tmp_path)
    shutil.copytree(env["DMG_APP"], destination)
    (destination / "Contents/Resources/fixture-cdhash").write_text("app-prior-4.7.1\n")
    sentinel = destination / "prior-state"
    sentinel.write_bytes(b"prior App")
    source = tmp_path / "source"
    _write_executable(
        source / "scripts/install-runtime-pack.sh",
        "#!/bin/bash\n"
        "printf 'RuntimeError: refusing to replace a newer active runtime with an older Runtime Pack (never downgrades installed tools) · candidate Runtime Pack 4.7.0 was built 20261229, older than active generation 4.7.1 was built 20261229\\n' >&2\n"
        "exit 1\n",
    )
    _resign_cold_archive(tmp_path, source)

    result = _run_cold(install, env)
    assert result.returncode == 1
    assert sentinel.read_bytes() == b"prior App"
    assert "refusing to replace a newer active runtime" in result.stderr
    assert "nothing was changed" not in result.stderr
    assert (
        "your active runtime was left unchanged and the previous Vibecrafted.app was restored"
        in result.stderr
    )
    log = (Path(env["VIBECRAFTED_HOME"]) / "install.log").read_text(encoding="utf-8")
    assert "app-restore · status=restored" in log


def test_macos_channel_downgrade_refusal_when_restore_fails_warns_app_updated(
    tmp_path: Path,
) -> None:
    install, destination, env = _cold_fixture(tmp_path)
    shutil.copytree(env["DMG_APP"], destination)
    (destination / "Contents/Resources/fixture-cdhash").write_text("app-prior-4.7.1\n")
    (destination / "prior-state").write_bytes(b"prior App")
    source = tmp_path / "source"
    _write_executable(
        source / "scripts/install-runtime-pack.sh",
        "#!/bin/bash\n"
        "printf 'RuntimeError: refusing to replace a newer active runtime with an older Runtime Pack (never downgrades installed tools) · candidate Runtime Pack 4.7.0 was built 20261229, older than active generation 4.7.1 was built 20261229\\n' >&2\n"
        "exit 1\n",
    )
    # Fail only on --mode restore while letting --mode replace succeed normally.
    helper_path = source / "scripts/vc-app-update.sh"
    helper_body = helper_path.read_text(encoding="utf-8")
    inject = (
        'for _arg in "$@"; do\n'
        '  if [[ "$_arg" == "restore" ]]; then\n'
        '    printf "Error: ditto failed to restore Vibecrafted.app\\n" >&2\n'
        "    exit 1\n"
        "  fi\n"
        "done\n"
    )
    helper_path.write_text(
        helper_body.replace("\nset -", "\n" + inject + "set -", 1),
        encoding="utf-8",
    )
    helper_path.chmod(0o755)
    _resign_cold_archive(tmp_path, source)

    result = _run_cold(install, env)
    assert result.returncode == 1
    assert "refusing to replace a newer active runtime" in result.stderr
    assert "ditto failed" not in result.stderr
    assert "nothing was changed" not in result.stderr
    assert (
        "was already updated and could not be automatically restored" in result.stderr
    )
    log = (Path(env["VIBECRAFTED_HOME"]) / "install.log").read_text(encoding="utf-8")
    assert "app-restore · status=failed · exit=1" in log


def test_macos_channel_downgrade_refusal_without_prior_app_warns_app_updated(
    tmp_path: Path,
) -> None:
    install, destination, env = _cold_fixture(tmp_path)
    assert not destination.exists()
    source = tmp_path / "source"
    _write_executable(
        source / "scripts/install-runtime-pack.sh",
        "#!/bin/bash\n"
        "printf 'RuntimeError: refusing to replace a newer active runtime with an older Runtime Pack (never downgrades installed tools) · candidate Runtime Pack 4.7.0 was built 20261229, older than active generation 4.7.1 was built 20261229\\n' >&2\n"
        "exit 1\n",
    )
    _resign_cold_archive(tmp_path, source)

    result = _run_cold(install, env)
    assert result.returncode == 1
    assert destination.is_dir()
    assert "refusing to replace a newer active runtime" in result.stderr
    assert "prior-app-missing" not in result.stderr
    assert "nothing was changed" not in result.stderr
    assert (
        "was already updated and could not be automatically restored" in result.stderr
    )
    log = (Path(env["VIBECRAFTED_HOME"]) / "install.log").read_text(encoding="utf-8")
    assert "app-restore · status=unavailable · reason=prior-app-missing" in log


def _run_macos_restore_outcome_from_state(
    tx_dir: Path,
    tx_id: str,
    paired_app: Path,
    *,
    python_usable: str = "1",
    python_bin: str = sys.executable,
) -> tuple[int, str]:
    source = BOOTSTRAP.read_text(encoding="utf-8")
    match = re.search(
        r"^macos_restore_outcome_from_state\(\)\s*\{.*?^PY_RESTORE_STATE\n\}",
        source,
        re.MULTILINE | re.DOTALL,
    )
    assert match is not None, "macos_restore_outcome_from_state not found in install.sh"
    script = (
        "set -euo pipefail\n"
        f"bootstrap_python_usable={python_usable!r}\n"
        f"bootstrap_python={python_bin!r}\n"
        f"app_tx_dir={str(tx_dir)!r}\n"
        f"app_tx_id={tx_id!r}\n"
        f"PAIRED_APP_ROOT={str(paired_app)!r}\n"
        + match.group(0)
        + "\nmacos_restore_outcome_from_state\n"
    )
    proc = subprocess.run(
        ["bash", "-c", script],
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    return proc.returncode, proc.stdout.strip()


def test_macos_restore_outcome_from_state_handles_all_outcomes_and_defensive_edges(
    tmp_path: Path,
) -> None:
    app = tmp_path / "Applications/Vibecrafted.app"
    app.mkdir(parents=True)
    tx_dir = tmp_path / "tx"
    tx_dir.mkdir()
    tx_id = "install-app-tx-123"

    # 1. Valid restore-receipt.json with replaced=True -> restored.
    (tx_dir / "restore-receipt.json").write_text(
        json.dumps(
            {
                "schema": "io.vetcoders.vibecrafted.app-replacement.v1",
                "transaction": tx_id,
                "mode": "restore",
                "destination": str(app),
                "phase": "receipt_written",
                "replaced": True,
            }
        ),
        encoding="utf-8",
    )
    assert _run_macos_restore_outcome_from_state(tx_dir, tx_id, app) == (0, "restored")
    (tx_dir / "restore-receipt.json").unlink()

    # 2. Restore journal phases: adopted/receipt_written/relaunching/relaunched -> restored;
    #    displacing/displaced/preparing/prepared/adopting -> partial.
    for phase in ("adopted", "receipt_written", "relaunching", "relaunched"):
        (tx_dir / "journal.json").write_text(
            json.dumps(
                {
                    "schema": "io.vetcoders.vibecrafted.app-update-journal.v1",
                    "transaction": tx_id,
                    "mode": "restore",
                    "destination": str(app),
                    "phase": phase,
                }
            ),
            encoding="utf-8",
        )
        assert _run_macos_restore_outcome_from_state(tx_dir, tx_id, app) == (
            0,
            "restored",
        ), phase

    for phase in ("displacing", "displaced", "preparing", "prepared", "adopting"):
        (tx_dir / "journal.json").write_text(
            json.dumps(
                {
                    "schema": "io.vetcoders.vibecrafted.app-update-journal.v1",
                    "transaction": tx_id,
                    "mode": "restore",
                    "destination": str(app),
                    "phase": phase,
                }
            ),
            encoding="utf-8",
        )
        assert _run_macos_restore_outcome_from_state(tx_dir, tx_id, app) == (
            0,
            "partial",
        ), phase

    # 3. Prior replace-mode journal, mismatched tx_id, mismatched destination -> failed.
    for bad_doc in (
        {
            "schema": "io.vetcoders.vibecrafted.app-update-journal.v1",
            "transaction": tx_id,
            "mode": "replace",
            "destination": str(app),
            "phase": "receipt_written",
        },
        {
            "schema": "io.vetcoders.vibecrafted.app-update-journal.v1",
            "transaction": "other-tx",
            "mode": "restore",
            "destination": str(app),
            "phase": "adopted",
        },
        {
            "schema": "io.vetcoders.vibecrafted.app-update-journal.v1",
            "transaction": tx_id,
            "mode": "restore",
            "destination": str(tmp_path / "Other.app"),
            "phase": "adopted",
        },
    ):
        (tx_dir / "journal.json").write_text(json.dumps(bad_doc), encoding="utf-8")
        assert _run_macos_restore_outcome_from_state(tx_dir, tx_id, app) == (
            0,
            "failed",
        )

    # 4. Malformed JSON, missing python3, and symlinked/loop PAIRED_APP_ROOT never crash under set -euo pipefail.
    (tx_dir / "restore-receipt.json").write_text("{corrupt", encoding="utf-8")
    (tx_dir / "journal.json").write_text("[]", encoding="utf-8")
    assert _run_macos_restore_outcome_from_state(tx_dir, tx_id, app) == (0, "failed")
    assert _run_macos_restore_outcome_from_state(
        tx_dir, tx_id, app, python_usable="0"
    ) == (0, "failed")
    assert _run_macos_restore_outcome_from_state(
        tx_dir, tx_id, app, python_usable="1", python_bin="/nonexistent/python3"
    ) == (0, "failed")

    other_app = tmp_path / "Other.app"
    other_app.mkdir()
    symlink_app = tmp_path / "Symlink.app"
    symlink_app.symlink_to(other_app)
    loop_a = tmp_path / "LoopA.app"
    loop_b = tmp_path / "LoopB.app"
    loop_a.symlink_to(loop_b)
    loop_b.symlink_to(loop_a)
    (tx_dir / "restore-receipt.json").write_text(
        json.dumps(
            {
                "schema": "io.vetcoders.vibecrafted.app-replacement.v1",
                "transaction": tx_id,
                "mode": "restore",
                "destination": str(app),
                "phase": "receipt_written",
                "replaced": True,
            }
        ),
        encoding="utf-8",
    )
    assert _run_macos_restore_outcome_from_state(tx_dir, tx_id, symlink_app) == (
        0,
        "failed",
    )
    assert _run_macos_restore_outcome_from_state(tx_dir, tx_id, loop_a) == (0, "failed")


def _inject_restore_exit_with_state(
    helper_path: Path, *, phase: str, exit_code: int, write_receipt: bool = False
) -> None:
    """Wrap vc-app-update.sh so --mode restore writes restore state and exits non-zero."""
    helper_body = helper_path.read_text(encoding="utf-8")
    receipt_block = (
        '    cat > "$_receipt" <<EOF_RECEIPT\n'
        '{"schema":"io.vetcoders.vibecrafted.app-replacement.v1","transaction":"$_tx","mode":"restore","destination":"$_dest","phase":"receipt_written","replaced":true}\n'
        "EOF_RECEIPT\n"
        if write_receipt
        else ""
    )
    inject = (
        '_is_restore=0 _dest="" _journal="" _receipt="" _tx="" _prev=""\n'
        'for _arg in "$@"; do\n'
        '  case "$_prev" in\n'
        '    --destination) _dest="$_arg" ;;\n'
        '    --journal) _journal="$_arg" ;;\n'
        '    --receipt) _receipt="$_arg" ;;\n'
        '    --transaction) _tx="$_arg" ;;\n'
        '    --mode) [[ "$_arg" == "restore" ]] && _is_restore=1 ;;\n'
        "  esac\n"
        '  _prev="$_arg"\n'
        "done\n"
        'if [[ "$_is_restore" == "1" ]]; then\n'
        '  cat > "$_journal" <<EOF_JOURNAL\n'
        f'{{"schema":"io.vetcoders.vibecrafted.app-update-journal.v1","transaction":"$_tx","mode":"restore","destination":"$_dest","phase":"{phase}"}}\n'
        "EOF_JOURNAL\n"
        + receipt_block
        + f'  printf "Error: simulated restore exit {exit_code} at phase {phase}\\n" >&2\n'
        f"  exit {exit_code}\n"
        "fi\n"
    )
    helper_path.write_text(
        helper_body.replace("\nset -", "\n" + inject + "set -", 1),
        encoding="utf-8",
    )
    helper_path.chmod(0o755)


@pytest.mark.parametrize(
    ("phase", "write_receipt"),
    [("adopted", False), ("receipt_written", True)],
)
def test_macos_channel_downgrade_refusal_nonzero_restore_after_adoption_reports_restored_with_warning(
    tmp_path: Path, phase: str, write_receipt: bool
) -> None:
    install, destination, env = _cold_fixture(tmp_path)
    shutil.copytree(env["DMG_APP"], destination)
    (destination / "Contents/Resources/fixture-cdhash").write_text("app-prior-4.7.1\n")
    (destination / "prior-state").write_bytes(b"prior App")
    source = tmp_path / "source"
    _write_executable(
        source / "scripts/install-runtime-pack.sh",
        "#!/bin/bash\n"
        "printf 'RuntimeError: refusing to replace a newer active runtime with an older Runtime Pack (never downgrades installed tools) · candidate Runtime Pack 4.7.0 was built 20261229, older than active generation 4.7.1 was built 20261229\\n' >&2\n"
        "exit 1\n",
    )
    _inject_restore_exit_with_state(
        source / "scripts/vc-app-update.sh",
        phase=phase,
        exit_code=17,
        write_receipt=write_receipt,
    )
    _resign_cold_archive(tmp_path, source)

    result = _run_cold(install, env)
    assert result.returncode == 1
    assert "refusing to replace a newer active runtime" in result.stderr
    assert "simulated restore exit" not in result.stderr
    assert "nothing was changed" not in result.stderr
    assert "could not be automatically restored" not in result.stderr
    assert (
        "was restored, although a post-restore bookkeeping step failed (exit 17)"
        in result.stderr
    )
    log = (Path(env["VIBECRAFTED_HOME"]) / "install.log").read_text(encoding="utf-8")
    assert "app-restore · status=restored-with-warning · exit=17" in log


@pytest.mark.parametrize("phase", ["displaced", "adopting"])
def test_macos_channel_downgrade_refusal_nonzero_restore_midway_reports_partial(
    tmp_path: Path, phase: str
) -> None:
    install, destination, env = _cold_fixture(tmp_path)
    shutil.copytree(env["DMG_APP"], destination)
    (destination / "Contents/Resources/fixture-cdhash").write_text("app-prior-4.7.1\n")
    (destination / "prior-state").write_bytes(b"prior App")
    source = tmp_path / "source"
    _write_executable(
        source / "scripts/install-runtime-pack.sh",
        "#!/bin/bash\n"
        "printf 'RuntimeError: refusing to replace a newer active runtime with an older Runtime Pack (never downgrades installed tools) · candidate Runtime Pack 4.7.0 was built 20261229, older than active generation 4.7.1 was built 20261229\\n' >&2\n"
        "exit 1\n",
    )
    _inject_restore_exit_with_state(
        source / "scripts/vc-app-update.sh",
        phase=phase,
        exit_code=11,
        write_receipt=False,
    )
    _resign_cold_archive(tmp_path, source)

    result = _run_cold(install, env)
    assert result.returncode == 1
    assert "refusing to replace a newer active runtime" in result.stderr
    assert "simulated restore exit" not in result.stderr
    assert "nothing was changed" not in result.stderr
    assert "was restored" not in result.stderr
    assert "was interrupted mid-way (exit 11)" in result.stderr
    log = (Path(env["VIBECRAFTED_HOME"]) / "install.log").read_text(encoding="utf-8")
    assert "app-restore · status=partial · exit=11" in log
