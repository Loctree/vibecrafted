#!/usr/bin/env python3
"""Operator wrapper for fail-closed Windows Authenticode release signing.

Drives ``scripts/sign-windows-release.ps1`` either on this Windows host
(``--mode local``) or on a signing host reached over OpenSSH (``--mode ssh``),
then re-verifies everything that came back instead of trusting the host:
artifact set and signing order, pre-sign hashes, post-sign hashes, embedded
Authenticode structure, sibling ``.sha256`` files and ``SHA256SUMS.windows``.
Only then it writes ``windows-signing-receipt.json``.

The unsigned staging directory is never modified; signed artifacts land in a
fresh ``--output-dir``. See docs/release/WINDOWS_CERTUM_SIGNING.md.

Exit codes: 0 ok, 2 invalid input or missing tool, 3 sign failure,
4 verification/integrity failure, 5 smartcard PIN / non-interactive session
failure, 6 transport failure.
"""

from __future__ import annotations

import argparse
import base64
import datetime as _dt
import hashlib
import json
import os
import re
import secrets
import shutil
import struct
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

RECEIPT_SCHEMA = "io.vetcoders.vibecrafted.windows-signing-receipt.v1"
HOST_RECEIPT_SCHEMA = "io.vetcoders.vibecrafted.windows-signing-host-receipt.v1"
PLAN_SCHEMA = "io.vetcoders.vibecrafted.windows-signing-plan.v1"
RECEIPT_NAME = "windows-signing-receipt.json"
HOST_RECEIPT_NAME = "windows-signing-host-receipt.json"
SUMS_NAME = "SHA256SUMS.windows"
SIGNER_SCRIPT = Path(__file__).resolve().with_name("sign-windows-release.ps1")
DEFAULT_TIMESTAMP_URL = "http://time.certum.pl"
CI_RECEIPT_NAME = "windows-release.json"
# Outputs of an earlier signing run must never be mistaken for fresh input.
STALE_BINDINGS = (RECEIPT_NAME, HOST_RECEIPT_NAME, SUMS_NAME)

EXIT_INPUT = 2
EXIT_SIGN = 3
EXIT_VERIFY = 4
EXIT_SMARTCARD = 5
EXIT_TRANSPORT = 6

ROLE_ORDER = ("inner", "msi", "outer")
_THUMBPRINT = re.compile(r"[0-9A-F]{40}\Z")
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_TIMESTAMP_URL = re.compile(
    r"https?://[A-Za-z0-9.-]+(?::[0-9]{1,5})?(?:/[A-Za-z0-9._~/-]*)?\Z"
)
_SSH_HOST = re.compile(r"[A-Za-z0-9][A-Za-z0-9._@-]*\Z")
_REMOTE_DIR = re.compile(r"(?:[A-Za-z]:/)?[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*\Z")
_MSI_MAGIC = bytes.fromhex("d0cf11e0a1b11ae1")
# Compound-file directory entry name of an Authenticode-signed MSI.
_MSI_SIGNATURE_STREAM = "\x05DigitalSignature".encode("utf-16-le")
SMARTCARD_MARKERS = (
    "0x8010006e",
    "scard_w_cancelled_by_user",
    "0x80092006",
    "0x8010001f",
    "0x80100069",
    "0x8010000c",
    "the operation was canceled by the user",
    "cancelled by the user",
    "no certificates were found that met all the given criteria",
    "smart card",
)
SMARTCARD_HELP = (
    "The Certum card's private key needs its PIN entered in an interactive "
    "desktop session; a non-interactive SSH session cannot show the proCertum "
    "CardManager PIN dialog. Fix: (1) run the signer from an interactive "
    "console on the signing host with the card inserted and proCertum "
    "CardManager running (Smart Card service SCardSvr started), or (2) unlock "
    "the card in proCertum CardManager inside the logged-in desktop session and "
    "keep that session active before driving --mode ssh, or (3) use a PKCS#11 "
    "signing path that accepts the PIN non-interactively. If signtool reports "
    "that no certificate met the criteria, the card is not inserted/readable or "
    "VC_WIN_CERT_THUMBPRINT does not match its certificate. Nothing was "
    "skipped and no signed artifact was accepted."
)

Runner = Callable[[Sequence[str]], subprocess.CompletedProcess]


class SigningError(Exception):
    """Fail-closed refusal carrying the process exit code."""

    def __init__(self, message: str, code: int = EXIT_VERIFY) -> None:
        super().__init__(message)
        self.code = code


class SmartcardError(SigningError):
    def __init__(self, message: str) -> None:
        super().__init__(f"{message}\n{SMARTCARD_HELP}", EXIT_SMARTCARD)


@dataclass(frozen=True)
class Artifact:
    name: str
    role: str
    path: Path
    sha256: str
    size: int


def default_runner(argv: Sequence[str]) -> subprocess.CompletedProcess:
    return subprocess.run(list(argv), capture_output=True, text=True, check=False)


def sha256_file(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def normalize_thumbprint(value: str | None) -> str:
    if not value or not value.strip():
        raise SigningError(
            "no certificate thumbprint: pass --thumbprint or set VC_WIN_CERT_THUMBPRINT",
            EXIT_INPUT,
        )
    thumbprint = re.sub(r"\s", "", value).upper()
    if not _THUMBPRINT.match(thumbprint):
        raise SigningError(
            "certificate thumbprint must be exactly 40 hex characters (SHA-1)",
            EXIT_INPUT,
        )
    return thumbprint


def validate_timestamp_url(value: str | None) -> str:
    url = (value or "").strip() or DEFAULT_TIMESTAMP_URL
    if not _TIMESTAMP_URL.match(url):
        raise SigningError(
            f"timestamp URL must be a plain http:// or https:// RFC 3161 endpoint: {url}",
            EXIT_INPUT,
        )
    return url


def classify(names: Sequence[str]) -> list[tuple[str, str]]:
    """Return ``(name, role)`` in signing order: inner exe, msi, outer exe.

    An ``.exe`` is the outer installer when a sibling ``.msi`` shares its stem
    (the WiX Burn bundle next to its MSI); every other ``.exe`` is inner and is
    signed first. Ordinal name order inside each role, matching the host script.
    """
    msi_stems = {
        Path(name).stem.lower() for name in names if name.lower().endswith(".msi")
    }
    roles: dict[str, list[str]] = {role: [] for role in ROLE_ORDER}
    for name in names:
        lower = name.lower()
        if lower.endswith(".msi"):
            roles["msi"].append(name)
        elif lower.endswith(".exe"):
            roles["outer" if Path(name).stem.lower() in msi_stems else "inner"].append(
                name
            )
    return [(name, role) for role in ROLE_ORDER for name in sorted(roles[role])]


def _pe_security_directory_size(data: bytes) -> int | None:
    if len(data) < 64 or data[:2] != b"MZ":
        return None
    offset = struct.unpack_from("<I", data, 0x3C)[0]
    if offset + 26 > len(data) or data[offset : offset + 4] != b"PE\0\0":
        return None
    optional = offset + 24
    magic = struct.unpack_from("<H", data, optional)[0]
    if magic == 0x10B:
        directories = optional + 96
    elif magic == 0x20B:
        directories = optional + 112
    else:
        return None
    entry = directories + 4 * 8  # IMAGE_DIRECTORY_ENTRY_SECURITY
    if directories > len(data):
        return None
    count = struct.unpack_from("<I", data, directories - 4)[0]
    if count <= 4:
        return 0
    if entry + 8 > len(data):
        return None
    return struct.unpack_from("<I", data, entry + 4)[0]


def authenticode_present(path: Path) -> bool:
    """Structural check (not a trust check) that a PE/MSI carries a signature."""
    data = path.read_bytes()
    if path.suffix.lower() == ".msi":
        if data[:8] != _MSI_MAGIC:
            raise SigningError(f"{path.name} is not a compound-file MSI", EXIT_INPUT)
        return _MSI_SIGNATURE_STREAM in data
    size = _pe_security_directory_size(data)
    if size is None:
        raise SigningError(f"{path.name} is not a valid PE executable", EXIT_INPUT)
    return size > 0


def _sidecar_line(sha: str, name: str) -> str:
    return f"{sha}  {name}"


def discover(staging: Path) -> list[Artifact]:
    if not staging.is_dir():
        raise SigningError(f"staging directory does not exist: {staging}", EXIT_INPUT)
    for name in STALE_BINDINGS:
        if (staging / name).exists():
            raise SigningError(
                f"staging directory already contains {name}; sign the unsigned CI "
                "drafts before building release receipts",
                EXIT_INPUT,
            )
    names = [
        entry.name
        for entry in staging.iterdir()
        if entry.suffix.lower() in (".exe", ".msi")
    ]
    artifacts: list[Artifact] = []
    for name, role in classify(names):
        path = staging / name
        if path.is_symlink() or not path.is_file():
            raise SigningError(f"missing or non-regular artifact: {name}", EXIT_INPUT)
        if authenticode_present(path):
            raise SigningError(
                f"refusing mixed signed/unsigned input: {name} already carries an "
                "Authenticode signature; start from the unsigned CI drafts",
                EXIT_INPUT,
            )
        digest = sha256_file(path)
        sidecar = staging / f"{name}.sha256"
        if sidecar.exists() and (
            sidecar.read_text(encoding="ascii").split() != [digest, name]
        ):
            raise SigningError(
                f"unsigned draft does not match its checksum: {name}", EXIT_VERIFY
            )
        artifacts.append(Artifact(name, role, path, digest, path.stat().st_size))
    if not artifacts:
        raise SigningError(f"no *.exe or *.msi payloads in {staging}", EXIT_INPUT)
    return artifacts


def bind_ci_receipt(staging: Path, artifacts: list[Artifact]) -> dict | None:
    """Bind the drafts to the CI release receipt when it sits beside them.

    ``windows-release.json`` (product-key signed in CI) pins the unsigned
    MSI/EXE hashes that the native install jobs exercised. Signing input must
    be exactly those bytes, so the chain CI-attested -> sha256_before ->
    sha256_after stays provable. The receipt signature itself is not checked
    here.
    """
    path = staging / CI_RECEIPT_NAME
    if not path.exists():
        return None
    try:
        receipt = json.loads(path.read_text(encoding="utf-8"))
        attested = {
            receipt[key]["path"]: receipt[key]["sha256"] for key in ("msi", "exe")
        }
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise SigningError(
            f"{CI_RECEIPT_NAME} is unreadable: {exc}", EXIT_INPUT
        ) from exc
    drafts = {item.name: item.sha256 for item in artifacts}
    for name, digest in attested.items():
        if drafts.get(name) != digest:
            raise SigningError(
                f"unsigned draft {name} is not the CI-attested build in {CI_RECEIPT_NAME}",
                EXIT_VERIFY,
            )
    return {
        "path": CI_RECEIPT_NAME,
        "sha256": sha256_file(path),
        "bound": sorted(attested),
    }


def build_plan(
    staging: Path, thumbprint: str | None, timestamp_url: str | None
) -> tuple[dict, list[Artifact]]:
    thumb = normalize_thumbprint(thumbprint)
    url = validate_timestamp_url(timestamp_url)
    artifacts = discover(staging)
    ci_receipt = bind_ci_receipt(staging, artifacts)
    plan = {
        "schema": PLAN_SCHEMA,
        "thumbprint": thumb,
        "timestamp_url": url,
        "digest": "sha256",
        "timestamp_digest": "sha256",
        "ci_release_receipt": ci_receipt,
        "artifacts": [
            {
                "order": index,
                "name": item.name,
                "role": item.role,
                "sha256": item.sha256,
                "size": item.size,
            }
            for index, item in enumerate(artifacts, 1)
        ],
    }
    return plan, artifacts


def _ps_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _encoded(command: str) -> str:
    return base64.b64encode(command.encode("utf-16-le")).decode("ascii")


def _signer_arguments(
    staging: str, thumbprint: str, url: str, signtool: str | None
) -> list[tuple[str, str]]:
    args = [("-StagingDir", staging), ("-Thumbprint", thumbprint)]
    args.append(("-TimestampUrl", url))
    if signtool:
        args.append(("-SignToolPath", signtool))
    return args


def _raise_for_signer(result: subprocess.CompletedProcess) -> None:
    if result.returncode == 0:
        return
    output = f"{result.stdout or ''}\n{result.stderr or ''}"
    lowered = output.lower()
    tail = output.strip()[-2000:]
    if result.returncode == EXIT_SMARTCARD or any(
        marker in lowered for marker in SMARTCARD_MARKERS
    ):
        raise SmartcardError(f"smartcard signing failed:\n{tail}")
    code = (
        result.returncode
        if result.returncode in (EXIT_INPUT, EXIT_SIGN, EXIT_VERIFY)
        else EXIT_SIGN
    )
    raise SigningError(f"host signer failed (exit {result.returncode}):\n{tail}", code)


def _prepare_output(output: Path) -> None:
    if output.exists() and (not output.is_dir() or any(output.iterdir())):
        raise SigningError(
            f"output directory must be new or empty: {output}", EXIT_INPUT
        )
    output.mkdir(parents=True, exist_ok=True)


def sign_local(
    artifacts: list[Artifact],
    plan: dict,
    output: Path,
    *,
    runner: Runner,
    powershell: str,
    signtool: str | None,
) -> None:
    for item in artifacts:
        shutil.copy2(item.path, output / item.name)
    result = runner(
        [
            powershell,
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(SIGNER_SCRIPT),
            *(
                part
                for pair in _signer_arguments(
                    str(output), plan["thumbprint"], plan["timestamp_url"], signtool
                )
                for part in pair
            ),
        ]
    )
    _raise_for_signer(result)


def sign_ssh(
    artifacts: list[Artifact],
    plan: dict,
    output: Path,
    *,
    runner: Runner,
    host: str,
    remote_dir: str,
    signtool: str | None,
    keep_remote: bool,
) -> None:
    ssh = ["ssh", "-o", "BatchMode=yes", host]

    def remote_ps(command: str) -> subprocess.CompletedProcess:
        # -EncodedCommand keeps quoting identical whether the host's OpenSSH
        # default shell is cmd.exe or PowerShell.
        return runner(
            [
                *ssh,
                "powershell",
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-EncodedCommand",
                _encoded(command),
            ]
        )

    def transport(result: subprocess.CompletedProcess, step: str) -> None:
        if result.returncode != 0:
            detail = f"{result.stdout or ''}\n{result.stderr or ''}".strip()[-2000:]
            raise SigningError(
                f"{step} failed (exit {result.returncode}): {detail}", EXIT_TRANSPORT
            )

    remote = _ps_quote(remote_dir)
    transport(
        remote_ps(
            f"$ErrorActionPreference='Stop'; if (Test-Path -LiteralPath {remote}) "
            f"{{ Write-Error 'remote staging already exists'; exit 9 }}; "
            f"New-Item -ItemType Directory -Path {remote} | Out-Null"
        ),
        "remote staging setup",
    )
    try:
        transport(
            runner(
                [
                    "scp",
                    "-B",
                    "-q",
                    *(str(item.path) for item in artifacts),
                    str(SIGNER_SCRIPT),
                    f"{host}:{remote_dir}/",
                ]
            ),
            "upload",
        )
        signer = f"{remote_dir}/{SIGNER_SCRIPT.name}"
        arguments = " ".join(
            f"{flag} {_ps_quote(value)}"
            for flag, value in _signer_arguments(
                remote_dir, plan["thumbprint"], plan["timestamp_url"], signtool
            )
        )
        result = remote_ps(f"& {_ps_quote(signer)} {arguments}; exit $LASTEXITCODE")
        if result.returncode == 255:
            transport(result, "remote signer session")
        _raise_for_signer(result)
        fetch = [
            name for item in artifacts for name in (item.name, f"{item.name}.sha256")
        ] + [SUMS_NAME, HOST_RECEIPT_NAME]
        transport(
            runner(
                [
                    "scp",
                    "-B",
                    "-q",
                    *(f"{host}:{remote_dir}/{name}" for name in fetch),
                    f"{output}/",
                ]
            ),
            "download",
        )
    finally:
        if not keep_remote:
            cleanup = remote_ps(
                f"Remove-Item -LiteralPath {remote} -Recurse -Force -ErrorAction SilentlyContinue"
            )
            if cleanup.returncode != 0:
                print(
                    f"warning: remote staging cleanup failed for {remote_dir}",
                    file=sys.stderr,
                )


def _validate_authenticode(evidence: object, thumbprint: str, name: str) -> None:
    if not isinstance(evidence, dict) or evidence.get("status") != "Valid":
        raise SigningError(f"receipt does not attest Valid Authenticode for {name}")
    subject = evidence.get("subject")
    if (
        not isinstance(subject, str)
        or not subject.strip()
        or evidence.get("thumbprint") != thumbprint
    ):
        raise SigningError(f"invalid Authenticode signer identity for {name}")
    timestamp = evidence.get("timestamp")
    if not isinstance(timestamp, dict) or timestamp.get("protocol") != "RFC3161":
        raise SigningError(f"missing RFC 3161 timestamp for {name}")
    authority = timestamp.get("authority")
    if not isinstance(authority, str) or not authority.strip():
        raise SigningError(f"missing timestamp authority for {name}")


def _is_sha256(value: object) -> bool:
    return isinstance(value, str) and _SHA256.fullmatch(value) is not None


def validate_signing_receipt(receipt: object) -> dict:
    """Validate the wrapper receipt, including the host's per-file evidence."""
    if not isinstance(receipt, dict) or receipt.get("schema") != RECEIPT_SCHEMA:
        raise SigningError("Windows signing receipt has an unexpected schema")
    if receipt.get("verified") is not True or receipt.get("unsigned_leftovers") != []:
        raise SigningError("Windows signing receipt does not attest the complete set")
    thumbprint = receipt.get("thumbprint")
    timestamp_url = receipt.get("timestamp_url")
    if (
        not isinstance(thumbprint, str)
        or not _THUMBPRINT.fullmatch(thumbprint)
        or not isinstance(timestamp_url, str)
        or not _TIMESTAMP_URL.fullmatch(timestamp_url)
        or receipt.get("digest") != "sha256"
        or receipt.get("timestamp_digest") != "sha256"
        or receipt.get("checksums_file") != SUMS_NAME
    ):
        raise SigningError("invalid Windows signing receipt parameters")
    try:
        _dt.datetime.strptime(receipt.get("signed_at"), "%Y-%m-%dT%H:%M:%SZ")
    except (TypeError, ValueError) as exc:
        raise SigningError("invalid Windows signing receipt time") from exc

    rows = receipt.get("artifacts")
    if not isinstance(rows, list) or not rows:
        raise SigningError("Windows signing receipt has no artifact list")
    actual = []
    for index, row in enumerate(rows, 1):
        name = row.get("name") if isinstance(row, dict) else None
        if (
            not isinstance(name, str)
            or any(character in name for character in "/\\:")
            or Path(name).suffix.lower() not in (".msi", ".exe")
        ):
            raise SigningError("invalid artifact name in Windows signing receipt")
        if (
            type(row.get("order")) is not int
            or row["order"] != index
            or row.get("verified") is not True
            or row.get("authenticode_present") is not True
            or not _is_sha256(row.get("sha256_before"))
            or not _is_sha256(row.get("sha256_after"))
            or row["sha256_before"] == row["sha256_after"]
            or any(
                type(row.get(size)) is not int or row[size] <= 0
                for size in ("size_before", "size_after")
            )
        ):
            raise SigningError(f"invalid Windows signing receipt artifact: {name}")
        _validate_authenticode(row.get("authenticode"), thumbprint, name)
        actual.append((name, row.get("role")))
    names = [name for name, _ in actual]
    if len({name.lower() for name in names}) != len(names) or classify(names) != actual:
        raise SigningError(
            "invalid Windows signing receipt artifact set or signing order"
        )
    return receipt


def verify_output(plan: dict, artifacts: list[Artifact], output: Path) -> dict:
    """Re-verify the signed set locally; never trust the host receipt alone."""
    host_path = output / HOST_RECEIPT_NAME
    if not host_path.is_file():
        raise SigningError("host signing receipt is missing")
    try:
        host = json.loads(host_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise SigningError(f"host signing receipt is unreadable: {exc}") from exc
    if not isinstance(host, dict) or host.get("schema") != HOST_RECEIPT_SCHEMA:
        raise SigningError("host signing receipt has an unexpected schema")
    if host.get("verified") is not True:
        raise SigningError("host signing receipt does not attest verification")
    if (
        host.get("thumbprint") != plan["thumbprint"]
        or host.get("timestamp_url") != plan["timestamp_url"]
        or host.get("digest") != "sha256"
        or host.get("timestamp_digest") != "sha256"
    ):
        raise SigningError("host signed with parameters that differ from the plan")
    rows = host.get("artifacts")
    if isinstance(rows, dict):  # PowerShell 5.1 collapses one-element arrays
        rows = [rows]
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise SigningError("host signing receipt has no artifact list")
    expected = [(item.name, item.role) for item in artifacts]
    actual = [(row.get("name"), row.get("role")) for row in rows]
    if actual != expected:
        raise SigningError(
            f"host signing order {actual} differs from the plan {expected}"
        )
    produced = sorted(
        entry.name
        for entry in output.iterdir()
        if entry.suffix.lower() in (".exe", ".msi")
    )
    if produced != sorted(name for name, _ in expected):
        raise SigningError(f"signed artifact set differs from the plan: {produced}")

    records = []
    sums: list[str] = []
    for index, (item, row) in enumerate(zip(artifacts, rows, strict=True), 1):
        path = output / item.name
        after = sha256_file(path)
        if row.get("verified") is not True:
            raise SigningError(f"host did not verify {item.name}")
        if row.get("sha256_before") != item.sha256:
            raise SigningError(f"host signed different bytes for {item.name}")
        if after == item.sha256:
            raise SigningError(f"{item.name} is unchanged; it was not signed")
        if row.get("sha256_after") != after:
            raise SigningError(f"{item.name} differs from the host-verified bytes")
        if not authenticode_present(path):
            raise SigningError(f"{item.name} carries no Authenticode signature")
        sidecar = output / f"{item.name}.sha256"
        if not sidecar.is_file() or sidecar.read_text(encoding="ascii").split() != [
            after,
            item.name,
        ]:
            raise SigningError(f"checksum sidecar is stale for {item.name}")
        sums.append(_sidecar_line(after, item.name))
        records.append(
            {
                "order": index,
                "name": item.name,
                "role": item.role,
                "sha256_before": item.sha256,
                "sha256_after": after,
                "size_before": item.size,
                "size_after": path.stat().st_size,
                "authenticode_present": True,
                "verified": True,
                "authenticode": row.get("authenticode"),
            }
        )
    sums_path = output / SUMS_NAME
    if not sums_path.is_file():
        raise SigningError(f"{SUMS_NAME} is missing")
    lines = sorted(
        " ".join(line.split())
        for line in sums_path.read_text(encoding="ascii").splitlines()
        if line.strip()
    )
    if lines != sorted(" ".join(line.split()) for line in sums):
        raise SigningError(f"{SUMS_NAME} disagrees with the signed artifacts")
    return validate_signing_receipt(
        {
            "schema": RECEIPT_SCHEMA,
            "thumbprint": plan["thumbprint"],
            "timestamp_url": plan["timestamp_url"],
            "digest": "sha256",
            "timestamp_digest": "sha256",
            "checksums_file": SUMS_NAME,
            "ci_release_receipt": plan.get("ci_release_receipt"),
            "signed_at": _dt.datetime.now(_dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "verified": True,
            "unsigned_leftovers": [],
            "artifacts": records,
        }
    )


def run(
    *,
    staging: Path,
    output: Path,
    mode: str,
    thumbprint: str | None,
    timestamp_url: str | None,
    ssh_host: str | None = None,
    remote_dir: str | None = None,
    signtool: str | None = None,
    powershell: str = "powershell",
    keep_remote: bool = False,
    runner: Runner = default_runner,
) -> dict:
    plan, artifacts = build_plan(staging, thumbprint, timestamp_url)
    if output.resolve() == staging.resolve():
        raise SigningError("output directory must differ from staging", EXIT_INPUT)
    if mode == "ssh":
        if not ssh_host or not _SSH_HOST.match(ssh_host):
            raise SigningError("--mode ssh requires a valid --ssh-host", EXIT_INPUT)
        remote_dir = remote_dir or (
            f"vc-signing-{_dt.datetime.now(_dt.UTC):%Y%m%dT%H%M%S}-{secrets.token_hex(3)}"
        )
        if not _REMOTE_DIR.match(remote_dir) or ".." in remote_dir.split("/"):
            raise SigningError(f"unsafe --remote-dir: {remote_dir}", EXIT_INPUT)
    elif mode != "local":
        raise SigningError(f"unknown mode: {mode}", EXIT_INPUT)
    if mode == "local" and shutil.which(powershell) is None:
        raise SigningError(
            f"{powershell} not found; --mode local runs on the Windows signing host",
            EXIT_INPUT,
        )
    created = not output.exists()
    _prepare_output(output)
    try:
        _sign_and_verify(
            artifacts,
            plan,
            output,
            mode=mode,
            runner=runner,
            ssh_host=ssh_host or "",
            remote_dir=remote_dir or "",
            signtool=signtool,
            powershell=powershell,
            keep_remote=keep_remote,
        )
    except BaseException:
        # A failed run must not leave an upload-ready directory behind.
        _purge_output(output, remove=created)
        raise
    return json.loads((output / RECEIPT_NAME).read_text(encoding="utf-8"))


def _purge_output(output: Path, *, remove: bool) -> None:
    if remove:
        shutil.rmtree(output, ignore_errors=True)
        return
    for entry in output.iterdir():
        if entry.is_dir() and not entry.is_symlink():
            shutil.rmtree(entry, ignore_errors=True)
        else:
            entry.unlink(missing_ok=True)


def _sign_and_verify(
    artifacts: list[Artifact],
    plan: dict,
    output: Path,
    *,
    mode: str,
    runner: Runner,
    ssh_host: str,
    remote_dir: str,
    signtool: str | None,
    powershell: str,
    keep_remote: bool,
) -> None:
    if mode == "ssh":
        sign_ssh(
            artifacts,
            plan,
            output,
            runner=runner,
            host=ssh_host,
            remote_dir=remote_dir,
            signtool=signtool,
            keep_remote=keep_remote,
        )
    else:
        sign_local(
            artifacts,
            plan,
            output,
            runner=runner,
            powershell=powershell,
            signtool=signtool,
        )
    receipt = verify_output(plan, artifacts, output)
    (output / RECEIPT_NAME).write_text(
        json.dumps(receipt, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )


def main(argv: Sequence[str] | None = None, runner: Runner = default_runner) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--staging-dir", required=True, type=Path)
    parser.add_argument("--output-dir", type=Path)
    parser.add_argument("--mode", choices=("local", "ssh"), default="local")
    parser.add_argument("--ssh-host", default=os.environ.get("VC_WIN_SIGN_HOST"))
    parser.add_argument("--remote-dir")
    parser.add_argument(
        "--thumbprint", default=os.environ.get("VC_WIN_CERT_THUMBPRINT")
    )
    parser.add_argument(
        "--timestamp-url", default=os.environ.get("VC_WIN_TIMESTAMP_URL")
    )
    parser.add_argument(
        "--signtool-path", default=os.environ.get("VC_WIN_SIGNTOOL_PATH")
    )
    parser.add_argument("--powershell", default="powershell")
    parser.add_argument("--keep-remote", action="store_true")
    parser.add_argument(
        "--dry-run",
        "--plan-only",
        dest="dry_run",
        action="store_true",
        help="validate inputs and print the ordered signing plan; sign nothing",
    )
    args = parser.parse_args(argv)
    try:
        if args.dry_run:
            plan, _ = build_plan(args.staging_dir, args.thumbprint, args.timestamp_url)
            plan["mode"] = args.mode
            print(json.dumps(plan, indent=2))
            return 0
        if args.output_dir is None:
            raise SigningError("--output-dir is required to sign", EXIT_INPUT)
        receipt = run(
            staging=args.staging_dir,
            output=args.output_dir,
            mode=args.mode,
            thumbprint=args.thumbprint,
            timestamp_url=args.timestamp_url,
            ssh_host=args.ssh_host,
            remote_dir=args.remote_dir,
            signtool=args.signtool_path,
            powershell=args.powershell,
            keep_remote=args.keep_remote,
            runner=runner,
        )
    except SigningError as exc:
        print(f"Windows signing refused: {exc}", file=sys.stderr)
        return exc.code
    except OSError as exc:
        print(f"Windows signing refused: {exc}", file=sys.stderr)
        return EXIT_TRANSPORT
    print(
        f"signed and verified {len(receipt['artifacts'])} artifact(s); "
        f"receipt: {args.output_dir / RECEIPT_NAME}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
