"""Offline contract for the Windows Authenticode (Certum) release signing path.

No live ssh, network, signtool or Windows: ``ssh``/``scp``/``powershell`` are
replaced by an in-process fake signing host that mirrors
``scripts/sign-windows-release.ps1`` behaviour on synthetic PE/MSI payloads.
"""

from __future__ import annotations

import base64
import hashlib
import importlib.util
import json
import re
import shutil
import struct
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
WRAPPER = REPO_ROOT / "scripts" / "windows_signing.py"
HOST_SCRIPT = REPO_ROOT / "scripts" / "sign-windows-release.ps1"
DOC = REPO_ROOT / "docs" / "release" / "WINDOWS_CERTUM_SIGNING.md"

_spec = importlib.util.spec_from_file_location("windows_signing", WRAPPER)
assert _spec and _spec.loader
ws = importlib.util.module_from_spec(_spec)
sys.modules["windows_signing"] = ws
_spec.loader.exec_module(ws)

THUMB = "AB" * 20
TS_URL = "http://time.certum.pl"
SSH_HOST = "signing-host.example"
INNER = "vc-helper.exe"
MSI = "Vibecrafted_9.9.9-20261221-0123abcd-windows-x64.msi"
OUTER = "Vibecrafted_9.9.9-20261221-0123abcd-windows-x64.exe"


@pytest.fixture(autouse=True)
def _no_signing_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "VC_WIN_CERT_THUMBPRINT",
        "VC_WIN_TIMESTAMP_URL",
        "VC_WIN_SIGNTOOL_PATH",
        "VC_WIN_SIGN_HOST",
    ):
        monkeypatch.delenv(name, raising=False)


# --- synthetic payloads -------------------------------------------------------


def make_pe(path: Path, filler: bytes = b"payload") -> None:
    dos = bytearray(64)
    dos[:2] = b"MZ"
    struct.pack_into("<I", dos, 0x3C, 64)
    coff = struct.pack("<HHIIIHH", 0x8664, 0, 0, 0, 0, 240, 0x22)
    optional = bytearray(112)
    struct.pack_into("<H", optional, 0, 0x20B)
    struct.pack_into("<I", optional, 108, 16)
    directories = bytes(16 * 8)
    path.write_bytes(
        bytes(dos) + b"PE\0\0" + coff + bytes(optional) + directories + filler
    )


def make_msi(path: Path, filler: bytes = b"msi-payload") -> None:
    path.write_bytes(bytes.fromhex("d0cf11e0a1b11ae1") + bytes(504) + filler)


def fake_authenticode(path: Path) -> None:
    data = bytearray(path.read_bytes())
    blob = b"\x30\x82PKCS7-CERTUM-FAKE"
    if path.suffix.lower() == ".msi":
        data += "\x05DigitalSignature".encode("utf-16-le") + blob
    else:
        entry = 64 + 24 + 112 + 4 * 8
        struct.pack_into("<II", data, entry, len(data), len(blob))
        data += blob
    path.write_bytes(bytes(data))


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def write_sidecar(path: Path) -> None:
    Path(f"{path}.sha256").write_text(f"{sha(path)}  {path.name}\n", encoding="ascii")


@pytest.fixture()
def staging(tmp_path: Path) -> Path:
    root = tmp_path / "unsigned"
    root.mkdir()
    make_msi(root / MSI)
    make_pe(root / OUTER, b"burn-bundle")
    make_pe(root / INNER, b"inner-tool")
    for name in (MSI, OUTER):
        write_sidecar(root / name)
    (
        root / "Vibecrafted_RuntimePack_9.9.9-20261221-0123abcd-win32-x64.tar.gz"
    ).write_bytes(b"pack")
    return root


# --- fake signing host --------------------------------------------------------


class FakeHost:
    """Plays OpenSSH + Windows PowerShell + signtool for one signing host."""

    def __init__(self, root: Path, failure: str | None = None) -> None:
        self.root = root
        self.failure = failure
        self.calls: list[list[str]] = []
        self.sign_order: list[str] = []
        self.verified: list[str] = []
        self.cleaned = False
        root.mkdir(parents=True, exist_ok=True)

    # The host-side half, mirroring sign-windows-release.ps1.
    def sign_dir(
        self, stage: Path, thumbprint: str, url: str
    ) -> subprocess.CompletedProcess:
        names = [
            p.name for p in stage.iterdir() if p.suffix.lower() in (".exe", ".msi")
        ]
        records = []
        for index, (name, role) in enumerate(ws.classify(names), 1):
            path = stage / name
            before = sha(path)
            self.sign_order.append(name)
            if self.failure == "smartcard":
                return subprocess.CompletedProcess(
                    [], 5, "", "SignTool Error: SCARD_W_CANCELLED_BY_USER 0x8010006E"
                )
            if self.failure == "sign":
                return subprocess.CompletedProcess(
                    [], 3, "", "SignTool Error: timestamp server unreachable"
                )
            fake_authenticode(path)
            if self.failure == "verify":
                return subprocess.CompletedProcess(
                    [], 4, "", "SignTool Error: chain not trusted"
                )
            self.verified.append(name)
            records.append(
                {
                    "order": index,
                    "name": name,
                    "role": role,
                    "sha256_before": before,
                    "sha256_after": sha(path),
                    "verified": True,
                    "authenticode": {
                        "status": "Valid",
                        "subject": "CN=Fixture Publisher",
                        "thumbprint": thumbprint,
                        "timestamp": {
                            "protocol": "RFC3161",
                            "authority": "CN=Fixture Timestamp Authority",
                        },
                    },
                }
            )
        if self.failure == "tamper_after":
            (stage / records[-1]["name"]).write_bytes(b"swapped after verify")
        if self.failure == "reorder":
            records.reverse()
        if self.failure == "unsigned_leftover":
            path = stage / records[0]["name"]
            original = Path(self.unsigned_dir) / records[0]["name"]
            shutil.copy2(original, path)
            records[0]["sha256_after"] = sha(path)
        lines = []
        for record in sorted(records, key=lambda r: r["name"]):
            line = f"{record['sha256_after']}  {record['name']}"
            (stage / f"{record['name']}.sha256").write_text(
                line + "\n", encoding="ascii"
            )
            lines.append(line)
        if self.failure == "stale_sums":
            lines = lines[:-1]
        (stage / ws.SUMS_NAME).write_text("\n".join(lines) + "\n", encoding="ascii")
        receipt = {
            "schema": ws.HOST_RECEIPT_SCHEMA,
            "thumbprint": thumbprint,
            "timestamp_url": url,
            "digest": "sha256",
            "timestamp_digest": "sha256",
            "verified": True,
            "artifacts": records,
        }
        (stage / ws.HOST_RECEIPT_NAME).write_text(json.dumps(receipt), encoding="utf-8")
        return subprocess.CompletedProcess([], 0, "signed", "")

    def __call__(self, argv: Sequence[str]) -> subprocess.CompletedProcess:
        argv = list(argv)
        self.calls.append(argv)
        if argv[0] == "ssh":
            assert argv[1:3] == ["-o", "BatchMode=yes"]
            assert argv[3] == SSH_HOST
            assert argv[4] == "powershell" and argv[-2] == "-EncodedCommand"
            command = base64.b64decode(argv[-1]).decode("utf-16-le")
            if command.startswith("$ErrorActionPreference"):
                remote = re.search(
                    r"New-Item -ItemType Directory -Path '([^']+)'", command
                )[1]
                if (self.root / remote).exists():
                    return subprocess.CompletedProcess(argv, 9, "", "exists")
                (self.root / remote).mkdir(parents=True)
                return subprocess.CompletedProcess(argv, 0, "", "")
            if command.startswith("Remove-Item"):
                remote = re.search(r"-LiteralPath '([^']+)'", command)[1]
                shutil.rmtree(self.root / remote, ignore_errors=True)
                self.cleaned = True
                return subprocess.CompletedProcess(argv, 0, "", "")
            assert command.startswith("& '") and command.endswith(
                "; exit $LASTEXITCODE"
            )
            stage = re.search(r"-StagingDir '([^']+)'", command)[1]
            thumb = re.search(r"-Thumbprint '([^']+)'", command)[1]
            url = re.search(r"-TimestampUrl '([^']+)'", command)[1]
            return self.sign_dir(self.root / stage, thumb, url)
        if argv[0] == "scp":
            assert argv[1:3] == ["-B", "-q"]
            sources, dest = argv[3:-1], argv[-1]
            if dest.startswith(f"{SSH_HOST}:"):
                target = self.root / dest.split(":", 1)[1]
                for src in sources:
                    shutil.copy2(src, target / Path(src).name)
            else:
                for src in sources:
                    remote = self.root / src.split(":", 1)[1]
                    shutil.copy2(remote, Path(dest) / remote.name)
            return subprocess.CompletedProcess(argv, 0, "", "")
        if argv[0] == "powershell":
            assert argv[argv.index("-File") + 1] == str(HOST_SCRIPT)
            stage = Path(argv[argv.index("-StagingDir") + 1])
            return self.sign_dir(
                stage,
                argv[argv.index("-Thumbprint") + 1],
                argv[argv.index("-TimestampUrl") + 1],
            )
        raise AssertionError(f"unexpected command: {argv}")


def leftovers(out: Path) -> list[str]:
    """Upload-ready files a failed run left behind (must always be empty)."""
    if not out.exists():
        return []
    return sorted(p.name for p in out.iterdir())


def ssh_run(staging: Path, out: Path, host: FakeHost, **kw):
    host.unsigned_dir = str(staging)
    return ws.run(
        staging=staging,
        output=out,
        mode="ssh",
        thumbprint=kw.pop("thumbprint", THUMB),
        timestamp_url=kw.pop("timestamp_url", TS_URL),
        ssh_host=SSH_HOST,
        remote_dir="vc-signing-test",
        runner=host,
        **kw,
    )


# --- ordering -----------------------------------------------------------------


def test_classify_signs_inner_exe_before_msi_before_outer_installer() -> None:
    order = ws.classify([OUTER, MSI, "b.exe", INNER, "notes.txt"])
    assert order == [
        ("b.exe", "inner"),
        (INNER, "inner"),
        (MSI, "msi"),
        (OUTER, "outer"),
    ]


def test_ssh_run_signs_in_nested_first_order(staging: Path, tmp_path: Path) -> None:
    host = FakeHost(tmp_path / "host")
    receipt = ssh_run(staging, tmp_path / "signed", host)
    assert host.sign_order == [INNER, MSI, OUTER]
    assert [a["name"] for a in receipt["artifacts"]] == [INNER, MSI, OUTER]
    assert [a["role"] for a in receipt["artifacts"]] == ["inner", "msi", "outer"]


def test_host_script_orders_roles_and_sorts_ordinally() -> None:
    body = HOST_SCRIPT.read_text(encoding="ascii")
    assert 'foreach ($role in @("inner", "msi", "outer"))' in body
    assert "[System.StringComparer]::Ordinal" in body


# --- argument validation --------------------------------------------------------


@pytest.mark.parametrize(
    "value",
    ["", None, "AB" * 19, "AB" * 21, "G" * 40, "0x" + "AB" * 19],
)
def test_invalid_thumbprints_are_refused(value) -> None:
    with pytest.raises(ws.SigningError) as exc:
        ws.normalize_thumbprint(value)
    assert exc.value.code == ws.EXIT_INPUT


def test_thumbprint_is_normalized() -> None:
    spaced = " ".join(["ab"] * 20)
    assert ws.normalize_thumbprint(spaced) == THUMB


@pytest.mark.parametrize(
    "url", ["ftp://time.certum.pl", "time.certum.pl", "http://x;calc", "http://a b"]
)
def test_invalid_timestamp_urls_are_refused(url: str) -> None:
    with pytest.raises(ws.SigningError):
        ws.validate_timestamp_url(url)


def test_timestamp_url_defaults_to_certum_rfc3161() -> None:
    assert ws.validate_timestamp_url(None) == "http://time.certum.pl"
    assert (
        ws.validate_timestamp_url("https://ts.example/rfc3161")
        == "https://ts.example/rfc3161"
    )


def test_signtool_invocation_uses_sha256_and_rfc3161_and_verifies_pa() -> None:
    body = HOST_SCRIPT.read_text(encoding="ascii")
    assert '"sign", "/sha1", $Thumbprint, "/fd", "sha256"' in body
    assert '"/tr", $TimestampUrl, "/td", "sha256", "/v", $item.Path' in body
    assert '@("verify", "/pa", "/tw", "/v", $item.Path)' in body
    assert r"Windows Kits\10\bin" in body and r"x64\signtool.exe" in body
    for name in (
        "VC_WIN_CERT_THUMBPRINT",
        "VC_WIN_TIMESTAMP_URL",
        "VC_WIN_SIGNTOOL_PATH",
    ):
        assert f"$env:{name}" in body
    assert "[version]::TryParse" in body


def test_ssh_signer_command_carries_validated_args(
    staging: Path, tmp_path: Path
) -> None:
    host = FakeHost(tmp_path / "host")
    ssh_run(staging, tmp_path / "signed", host, thumbprint=THUMB.lower())
    commands = [
        base64.b64decode(c[-1]).decode("utf-16-le") for c in host.calls if c[0] == "ssh"
    ]
    signer = next(c for c in commands if c.startswith("& "))
    assert f"-Thumbprint '{THUMB}'" in signer
    assert f"-TimestampUrl '{TS_URL}'" in signer
    assert all("shell=True" not in " ".join(c) for c in host.calls)


# --- fail-closed paths ------------------------------------------------------------


@pytest.mark.parametrize(
    ("failure", "code"),
    [
        ("sign", ws.EXIT_SIGN),
        ("verify", ws.EXIT_VERIFY),
        ("smartcard", ws.EXIT_SMARTCARD),
    ],
)
def test_signer_failures_abort_and_accept_nothing(
    staging: Path, tmp_path: Path, failure: str, code: int
) -> None:
    host = FakeHost(tmp_path / "host", failure=failure)
    out = tmp_path / "signed"
    with pytest.raises(ws.SigningError) as exc:
        ssh_run(staging, out, host)
    assert exc.value.code == code
    assert leftovers(out) == []
    assert host.cleaned, "remote staging must be removed even after failure"
    assert host.sign_order == [INNER], "first failure must stop the run"


def test_smartcard_cancellation_explains_interactive_pin_unlock(
    staging: Path, tmp_path: Path
) -> None:
    host = FakeHost(tmp_path / "host", failure="smartcard")
    with pytest.raises(ws.SmartcardError) as exc:
        ssh_run(staging, tmp_path / "signed", host)
    message = str(exc.value)
    assert "0x8010006E" in message
    assert "interactive desktop session" in message
    assert "proCertum" in message and "PKCS#11" in message


def test_smartcard_marker_detected_even_with_generic_exit_code() -> None:
    result = subprocess.CompletedProcess([], 1, "", "Error: 0x80092006 smartcard")
    with pytest.raises(ws.SmartcardError):
        ws._raise_for_signer(result)


def test_main_maps_smartcard_failure_to_exit_5(
    staging: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    host = FakeHost(tmp_path / "host", failure="smartcard")
    host.unsigned_dir = str(staging)
    code = ws.main(
        [
            "--staging-dir", str(staging),
            "--output-dir", str(tmp_path / "signed"),
            "--mode", "ssh",
            "--ssh-host", SSH_HOST,
            "--remote-dir", "vc-signing-test",
            "--thumbprint", THUMB,
        ],
        runner=host,
    )  # fmt: skip
    assert code == ws.EXIT_SMARTCARD
    assert "SCARD_W_CANCELLED_BY_USER" in capsys.readouterr().err


def test_host_script_diagnoses_smartcard_codes_and_never_skips() -> None:
    body = HOST_SCRIPT.read_text(encoding="ascii")
    for marker in ("0x8010006E", "SCARD_W_CANCELLED_BY_USER", "0x80092006"):
        assert marker in body
    assert "$ExitSmartcard = 5" in body
    assert "interactive desktop session" in body
    assert "Nothing was skipped" in body
    # PS 5.1 would turn native stderr into a terminating error under Stop.
    assert "System.Diagnostics.ProcessStartInfo" in body
    assert "Read-Host" not in body and "-Password" not in body


@pytest.mark.parametrize(
    "failure", ["tamper_after", "reorder", "unsigned_leftover", "stale_sums"]
)
def test_wrapper_does_not_trust_host_receipt(
    staging: Path, tmp_path: Path, failure: str
) -> None:
    host = FakeHost(tmp_path / "host", failure=failure)
    out = tmp_path / "signed"
    with pytest.raises(ws.SigningError) as exc:
        ssh_run(staging, out, host)
    assert exc.value.code == ws.EXIT_VERIFY
    assert leftovers(out) == [], "failed verification must purge the output"


def test_failed_run_into_existing_empty_dir_keeps_dir_but_purges_contents(
    staging: Path, tmp_path: Path
) -> None:
    out = tmp_path / "signed"
    out.mkdir()
    with pytest.raises(ws.SigningError):
        ssh_run(staging, out, FakeHost(tmp_path / "host", failure="stale_sums"))
    assert out.is_dir() and leftovers(out) == []


def test_local_mode_sign_failure_leaves_no_half_signed_copies(
    staging: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ws.shutil, "which", lambda name: f"/fake/{name}")
    out = tmp_path / "signed"
    with pytest.raises(ws.SigningError) as exc:
        ws.run(
            staging=staging,
            output=out,
            mode="local",
            thumbprint=THUMB,
            timestamp_url=None,
            runner=FakeHost(tmp_path / "host", failure="verify"),
        )
    assert exc.value.code == ws.EXIT_VERIFY
    assert leftovers(out) == []


def test_already_signed_input_is_refused_as_mixed_state(staging: Path) -> None:
    fake_authenticode(staging / MSI)
    with pytest.raises(ws.SigningError, match="mixed signed/unsigned"):
        ws.build_plan(staging, THUMB, TS_URL)


def test_tampered_unsigned_draft_is_refused(staging: Path) -> None:
    (staging / OUTER).write_bytes((staging / OUTER).read_bytes() + b"x")
    with pytest.raises(ws.SigningError, match="does not match its checksum"):
        ws.build_plan(staging, THUMB, TS_URL)


def _write_ci_receipt(staging: Path, *, msi_sha: str | None = None) -> None:
    receipt = {
        "schema": "io.vetcoders.vibecrafted.windows-release-output.v1",
        "msi": {"path": MSI, "sha256": msi_sha or sha(staging / MSI)},
        "exe": {"path": OUTER, "sha256": sha(staging / OUTER)},
        "signing": {"runtime_pack": "product-key", "authenticode": "unsigned"},
    }
    (staging / "windows-release.json").write_text(json.dumps(receipt), encoding="utf-8")


def test_ci_release_receipt_binds_drafts_into_the_signing_receipt(
    staging: Path, tmp_path: Path
) -> None:
    _write_ci_receipt(staging)
    plan, _ = ws.build_plan(staging, THUMB, TS_URL)
    assert plan["ci_release_receipt"]["bound"] == sorted([MSI, OUTER])
    receipt = ssh_run(staging, tmp_path / "signed", FakeHost(tmp_path / "host"))
    bound = receipt["ci_release_receipt"]
    assert bound["sha256"] == sha(staging / "windows-release.json")
    before = {row["name"]: row["sha256_before"] for row in receipt["artifacts"]}
    ci = json.loads((staging / "windows-release.json").read_text(encoding="utf-8"))
    assert before[MSI] == ci["msi"]["sha256"] and before[OUTER] == ci["exe"]["sha256"]


def test_drafts_that_differ_from_ci_attested_build_are_refused(staging: Path) -> None:
    _write_ci_receipt(staging, msi_sha="0" * 64)
    with pytest.raises(ws.SigningError, match="not the CI-attested build"):
        ws.build_plan(staging, THUMB, TS_URL)


def test_previous_signing_outputs_are_refused_as_input(staging: Path) -> None:
    (staging / "SHA256SUMS.windows").write_text("", encoding="ascii")
    with pytest.raises(ws.SigningError, match="SHA256SUMS.windows"):
        ws.build_plan(staging, THUMB, TS_URL)


def test_output_dir_must_be_fresh(staging: Path, tmp_path: Path) -> None:
    out = tmp_path / "signed"
    out.mkdir()
    (out / "leftover.exe").write_bytes(b"x")
    with pytest.raises(ws.SigningError, match="new or empty"):
        ssh_run(staging, out, FakeHost(tmp_path / "host"))


@pytest.mark.parametrize("host", ["-oProxyCommand=calc", "", "a b"])
def test_ssh_host_is_validated(staging: Path, tmp_path: Path, host: str) -> None:
    with pytest.raises(ws.SigningError, match="ssh-host"):
        ws.run(
            staging=staging,
            output=tmp_path / "o",
            mode="ssh",
            thumbprint=THUMB,
            timestamp_url=None,
            ssh_host=host,
            runner=FakeHost(tmp_path / "h"),
        )


@pytest.mark.parametrize("remote", ["../escape", "a;b", "/abs", "a/../../b"])
def test_remote_dir_is_validated(staging: Path, tmp_path: Path, remote: str) -> None:
    with pytest.raises(ws.SigningError, match="remote-dir"):
        ws.run(
            staging=staging,
            output=tmp_path / "o",
            mode="ssh",
            thumbprint=THUMB,
            timestamp_url=None,
            ssh_host=SSH_HOST,
            remote_dir=remote,
            runner=FakeHost(tmp_path / "h"),
        )


def test_local_mode_refuses_without_powershell(staging: Path, tmp_path: Path) -> None:
    with pytest.raises(ws.SigningError, match="not found"):
        ws.run(
            staging=staging,
            output=tmp_path / "o",
            mode="local",
            thumbprint=THUMB,
            timestamp_url=None,
            powershell="definitely-not-powershell-xyz",
            runner=FakeHost(tmp_path / "h"),
        )


# --- checksums + receipt integrity --------------------------------------------------


def test_receipt_records_before_after_and_checksums(
    staging: Path, tmp_path: Path
) -> None:
    unsigned = {name: sha(staging / name) for name in (INNER, MSI, OUTER)}
    out = tmp_path / "signed"
    ssh_run(staging, out, FakeHost(tmp_path / "host"))
    receipt = json.loads((out / ws.RECEIPT_NAME).read_text(encoding="utf-8"))
    assert receipt["schema"] == "io.vetcoders.vibecrafted.windows-signing-receipt.v1"
    assert receipt["verified"] is True
    assert receipt["thumbprint"] == THUMB and receipt["timestamp_url"] == TS_URL
    assert receipt["unsigned_leftovers"] == []
    sums = (out / "SHA256SUMS.windows").read_text(encoding="ascii").split("\n")
    for row in receipt["artifacts"]:
        name = row["name"]
        assert row["sha256_before"] == unsigned[name]
        assert row["sha256_after"] == sha(out / name) != unsigned[name]
        assert row["verified"] is True and row["authenticode_present"] is True
        assert ws.authenticode_present(out / name)
        line = f"{row['sha256_after']}  {name}"
        assert (out / f"{name}.sha256").read_text(encoding="ascii").strip() == line
        assert line in sums
    # unsigned drafts stay untouched; nothing outside the plan is produced
    assert {n: sha(staging / n) for n in unsigned} == unsigned
    assert sorted(
        p.name for p in out.iterdir() if p.suffix in (".exe", ".msi")
    ) == sorted(unsigned)


def test_signed_sidecars_satisfy_release_manifest_checksum_contract(
    staging: Path, tmp_path: Path
) -> None:
    spec = importlib.util.spec_from_file_location(
        "windows_release_manifest",
        REPO_ROOT / "scripts" / "windows_release_manifest.py",
    )
    assert spec and spec.loader
    manifest = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(manifest)
    out = tmp_path / "signed"
    ssh_run(staging, out, FakeHost(tmp_path / "host"))
    for name in (MSI, OUTER):
        assert manifest._checksummed(out / name)["sha256"] == sha(out / name)


def test_local_mode_signs_a_copy_in_output_dir(
    staging: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ws.shutil, "which", lambda name: f"/fake/{name}")
    host = FakeHost(tmp_path / "host")
    out = tmp_path / "signed"
    receipt = ws.run(
        staging=staging,
        output=out,
        mode="local",
        thumbprint=THUMB,
        timestamp_url=None,
        signtool=r"C:\Program Files (x86)\Windows Kits\10\bin\10.0.1\x64\signtool.exe",
        runner=host,
    )
    assert host.sign_order == [INNER, MSI, OUTER]
    assert receipt["verified"] is True
    argv = host.calls[0]
    assert argv[:6] == [
        "powershell",
        "-NoProfile",
        "-NonInteractive",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
    ]
    assert argv[argv.index("-SignToolPath") + 1].endswith("signtool.exe")
    assert not ws.authenticode_present(staging / OUTER)


def test_host_script_writes_checksums_only_after_all_verified() -> None:
    body = HOST_SCRIPT.read_text(encoding="ascii")
    verify = body.index('@("verify", "/pa", "/tw", "/v", $item.Path)')
    sums = body.index('Join-Path $StagingDir "SHA256SUMS.windows"')
    sidecar = body.index('Join-Path $StagingDir "$name.sha256"')
    receipt = body.index("[System.IO.File]::WriteAllText($ReceiptPath")
    assert verify < sidecar < sums < receipt
    assert "NotSigned" in body, "pre-signed input must be refused on the host too"


# --- dry run ---------------------------------------------------------------------------


def test_dry_run_prints_ordered_plan_without_commands(
    staging: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    host = FakeHost(tmp_path / "host")
    code = ws.main(
        [
            "--staging-dir",
            str(staging),
            "--plan-only",
            "--mode",
            "ssh",
            "--thumbprint",
            THUMB,
        ],
        runner=host,
    )
    assert code == 0
    assert host.calls == []
    plan = json.loads(capsys.readouterr().out)
    assert plan["schema"] == "io.vetcoders.vibecrafted.windows-signing-plan.v1"
    assert [a["name"] for a in plan["artifacts"]] == [INNER, MSI, OUTER]
    assert plan["timestamp_url"] == TS_URL and plan["digest"] == "sha256"
    assert all(len(a["sha256"]) == 64 for a in plan["artifacts"])


def test_dry_run_without_thumbprint_fails_closed(
    staging: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert ws.main(["--staging-dir", str(staging), "--dry-run"]) == ws.EXIT_INPUT
    assert "VC_WIN_CERT_THUMBPRINT" in capsys.readouterr().err


def test_thumbprint_and_host_come_from_env(
    staging: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("VC_WIN_CERT_THUMBPRINT", THUMB.lower())
    monkeypatch.setenv("VC_WIN_TIMESTAMP_URL", "https://ts.example/tsa")
    assert ws.main(["--staging-dir", str(staging), "--dry-run"]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["thumbprint"] == THUMB
    assert plan["timestamp_url"] == "https://ts.example/tsa"


# --- deprivatization + static hygiene ----------------------------------------------------

_PRIVATE = [
    re.compile(r"\b10\.\d{1,3}\.\d{1,3}\.\d{1,3}\b"),
    re.compile(r"\b192\.168\.\d{1,3}\.\d{1,3}\b"),
    re.compile(r"\b172\.(1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}\b"),
    re.compile(r"\b100\.(6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3}\b"),
    re.compile(r"/Users/[A-Za-z]"),
    re.compile(r"/home/[a-z]"),
    re.compile(r"C:\\\\?Users\\\\?(?!Public)[A-Za-z]", re.IGNORECASE),
    re.compile(r"\bssh\s+windows\b"),
    re.compile(r"\b[0-9A-Fa-f]{40}\b"),
]


@pytest.mark.parametrize("path", [HOST_SCRIPT, WRAPPER, DOC], ids=lambda p: p.name)
def test_no_private_hosts_paths_or_baked_thumbprints(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    for pattern in _PRIVATE:
        assert not pattern.search(text), f"{path.name}: {pattern.pattern}"
    assert not re.search(r"(?i)\bpin\s*[=:]\s*\S", text), "no PIN may be baked in"


def test_ssh_mode_has_no_default_signing_host(
    staging: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code = ws.main(
        [
            "--staging-dir", str(staging),
            "--output-dir", str(tmp_path / "signed"),
            "--mode", "ssh",
            "--thumbprint", THUMB,
        ],
        runner=FakeHost(tmp_path / "host"),
    )  # fmt: skip
    assert code == ws.EXIT_INPUT
    assert "--ssh-host" in capsys.readouterr().err


def test_host_script_is_pure_ascii_for_windows_powershell_5() -> None:
    raw = HOST_SCRIPT.read_bytes()
    raw.decode("ascii")
    for token in ("??", "?.", " && ", " || "):
        assert token not in raw.decode("ascii")


def _strip_ps_strings_and_comments(text: str) -> str:
    out: list[str] = []
    i = 0
    while i < len(text):
        ch = text[i]
        if text.startswith("<#", i):
            i = text.index("#>", i) + 2
        elif ch == "#":
            i = text.find("\n", i)
            i = len(text) if i < 0 else i
        elif ch == "'":
            i += 1
            while not (text[i] == "'" and text[i + 1 : i + 2] != "'"):
                i += 2 if text[i : i + 2] == "''" else 1
            i += 1
        elif ch == '"':
            i += 1
            while text[i] != '"':
                i += 2 if text[i] == "`" else 1
            i += 1
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def test_host_script_brackets_balance() -> None:
    code = _strip_ps_strings_and_comments(HOST_SCRIPT.read_text(encoding="ascii"))
    stack: list[str] = []
    pairs = {")": "(", "}": "{", "]": "["}
    for ch in code:
        if ch in "({[":
            stack.append(ch)
        elif ch in pairs:
            assert stack and stack.pop() == pairs[ch]
    assert not stack


def test_release_docs_link_the_certum_flow() -> None:
    doc = DOC.read_text(encoding="utf-8")
    for needle in (
        "scripts/windows_signing.py --mode ssh",
        "VC_WIN_CERT_THUMBPRINT",
        "VC_WIN_TIMESTAMP_URL",
        "VC_WIN_SIGNTOOL_PATH",
        "SHA256SUMS.windows",
        "0x8010006E",
        "windows-release.json",
    ):
        assert needle in doc
    checklist = (REPO_ROOT / "docs" / "RELEASE_CHECKLIST.md").read_text(
        encoding="utf-8"
    )
    assert "release/WINDOWS_CERTUM_SIGNING.md" in checklist
