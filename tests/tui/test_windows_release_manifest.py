"""Release receipt boundaries; fabricated carriers never install native software."""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import struct
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest
import yaml

from scripts import windows_release_manifest as release
from scripts import windows_signing

SOURCE = "1" * 40
TERMINAL = "2" * 40
FRAME = "3" * 40
CONTROLLER = "4" * 40
GATES = {"cold_install": "success", "msi_install": "success", "exe_install": "success"}


@pytest.fixture(scope="module")
def signing(tmp_path_factory):
    directory = tmp_path_factory.mktemp("windows-receipt-test-key")
    key, public = directory / "fixture.key", directory / "fixture.pub"
    subprocess.run(
        [
            "openssl",
            "genpkey",
            "-algorithm",
            "RSA",
            "-pkeyopt",
            "rsa_keygen_bits:2048",
            "-out",
            str(key),
        ],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["openssl", "pkey", "-in", str(key), "-pubout", "-out", str(public)],
        check=True,
        capture_output=True,
    )
    return key, public


def checksum(path):
    Path(f"{path}.sha256").write_text(
        f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {path.name}\n",
        encoding="ascii",
    )


@pytest.fixture
def carriers(tmp_path, signing):
    pack = (
        tmp_path
        / f"Vibecrafted_RuntimePack_4.5.1-20261029-{SOURCE[:8]}-win32-x64.tar.gz"
    )
    msi = tmp_path / f"Vibecrafted_4.5.1-20261029-{SOURCE[:8]}-windows-x64.msi"
    exe = tmp_path / f"Vibecrafted_4.5.1-20261029-{SOURCE[:8]}-windows-x64.exe"
    msi.write_bytes(release._MSI_MAGIC + bytes(504))
    pe = bytearray(128 + 24 + 112 + 16 * 8)
    pe[:2] = b"MZ"
    struct.pack_into("<I", pe, 0x3C, 128)
    pe[128:132] = b"PE\0\0"
    struct.pack_into("<H", pe, 132, 0x014C)
    struct.pack_into("<H", pe, 128 + 24, 0x20B)
    struct.pack_into("<I", pe, 128 + 24 + 108, 16)
    exe.write_bytes(pe)
    provenance = {
        "schema": "io.vetcoders.vibecrafted.runtime-pack-provenance.v1",
        "version": "4.5.1",
        "carrier_basename": pack.name,
        "platform": "win32-x64",
        "architecture": "x64",
        "source_revisions": {
            "vibecrafted": SOURCE,
            "vc-terminal": TERMINAL,
            "vc-frame": FRAME,
        },
    }
    body = json.dumps(provenance).encode()
    with tarfile.open(pack, "w:gz") as archive:
        entry = tarfile.TarInfo("VibecraftedRuntime/runtime-pack-provenance.json")
        entry.size = len(body)
        archive.addfile(entry, io.BytesIO(body))
    for path in (pack, msi, exe):
        checksum(path)
    subprocess.run(
        [
            "openssl",
            "dgst",
            "-sha256",
            "-sign",
            str(signing[0]),
            "-out",
            str(pack) + ".sig",
            str(pack),
        ],
        check=True,
        capture_output=True,
    )
    return tmp_path, signing[1], pack, msi, exe


def receipt(carriers, **overrides):
    values = {
        "source_sha": SOURCE,
        "terminal_sha": TERMINAL,
        "frame_sha": FRAME,
        "controller_sha": CONTROLLER,
        "repository": "Loctree/vibecrafted",
        "run_id": 1234,
        "run_attempt": 1,
        "request_id": "a" * 24,
        "verification": GATES,
    }
    values.update(overrides)
    return release.build_manifest(carriers[0], carriers[1], **values)


def test_receipt_binds_actual_carriers_and_distinguishes_controller(carriers):
    result = receipt(carriers)
    assert result["source_revisions"]["vibecrafted"] == SOURCE
    assert result["workflow"]["controller_sha"] == CONTROLLER
    assert result["workflow"]["source_sha"] == SOURCE
    assert result["verification"] == GATES
    assert result["authenticode"] == {"status": "unsigned"}
    assert result["signing"]["authenticode"] == "unsigned"
    for role, path in zip(("runtime_pack", "msi", "exe"), carriers[2:], strict=True):
        assert result[role] == {
            "path": path.name,
            "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            "size": path.stat().st_size,
        }


@pytest.mark.parametrize("gate", list(GATES))
def test_no_receipt_for_a_failed_or_skipped_native_install(carriers, gate):
    with pytest.raises(ValueError, match="three native"):
        receipt(carriers, verification={**GATES, gate: "skipped"})


def test_receipt_requires_full_provenance_not_just_same_filename_prefix(carriers):
    with pytest.raises(ValueError, match="provenance"):
        receipt(carriers, source_sha=SOURCE[:8] + "5" * 32)


def test_receipt_rejects_wrong_donor_pin(carriers):
    with pytest.raises(ValueError, match="provenance"):
        receipt(carriers, frame_sha="6" * 40)


def test_receipt_rejects_controller_or_request_injection(carriers):
    with pytest.raises(ValueError, match="Git SHA"):
        receipt(carriers, controller_sha="main; run something")
    with pytest.raises(ValueError, match="request_id"):
        receipt(carriers, request_id="../unowned")


def test_receipt_rejects_changed_carrier_bytes(carriers):
    carriers[3].write_bytes(b"changed")
    with pytest.raises(ValueError, match="checksum"):
        receipt(carriers)


def test_receipt_rejects_crlf_checksum_sidecar(carriers):
    msi = carriers[3]
    digest = hashlib.sha256(msi.read_bytes()).hexdigest()
    Path(f"{msi}.sha256").write_bytes(f"{digest}  {msi.name}\r\n".encode("ascii"))
    with pytest.raises(ValueError, match="CRLF"):
        receipt(carriers)


def test_receipt_rejects_utc_midnight_date_split_between_pack_and_installers(
    carriers,
):
    msi = carriers[3]
    next_day = msi.with_name(msi.name.replace("-20261029-", "-20261030-"))
    msi.rename(next_day)
    Path(f"{msi}.sha256").unlink()
    checksum(next_day)
    with pytest.raises(ValueError, match="expected exactly one"):
        receipt(carriers)


@pytest.mark.parametrize("role", ("msi", "exe"))
def test_checksum_does_not_turn_a_source_archive_into_a_native_installer(
    carriers, role
):
    path = carriers[3 if role == "msi" else 4]
    path.write_bytes(b"not a native installer" * 8)
    checksum(path)
    with pytest.raises(ValueError, match="native"):
        receipt(carriers)


def test_receipt_rejects_rehearsal_material_even_with_a_valid_signature(carriers):
    Path(str(carriers[2]) + ".rehearsal.pub").write_text("test-only key")
    with pytest.raises(ValueError, match="rehearsal"):
        receipt(carriers)


def test_receipt_rejects_invalid_product_signature(carriers):
    Path(str(carriers[2]) + ".sig").write_bytes(b"not a product signature")
    with pytest.raises(ValueError, match="product key"):
        receipt(carriers)


def test_receipt_rejects_a_symlink_carrier(carriers):
    path = carriers[4]
    target = path.with_name("preserved.exe")
    path.rename(target)
    path.symlink_to(target)
    with pytest.raises(ValueError, match="non-regular"):
        receipt(carriers)


def test_workflow_receipt_waits_for_all_native_install_jobs():
    workflow = (
        Path(__file__).resolve().parents[2] / ".github/workflows/install-windows.yml"
    )
    data = yaml.safe_load(workflow.read_text())
    dispatch = data[True]["workflow_dispatch"]["inputs"]
    assert set(dispatch) == {
        "source_ref",
        "terminal_revision",
        "frame_revision",
        "request_id",
        "release_signing",
    }
    jobs = data["jobs"]
    assert set(jobs["windows-release"]["needs"]) == {
        "windows-runtime-pack",
        "windows-cold-install",
        "windows-installers",
        "windows-msi-install",
        "windows-exe-install",
    }
    assert "workflow_dispatch" in jobs["windows-release"]["if"]
    assert (
        jobs["windows-runtime-pack"]["steps"][1]["with"]["ref"]
        == "${{ steps.request.outputs.source_sha }}"
    )
    for job in ("windows-cold-install", "windows-installers"):
        assert (
            jobs[job]["steps"][0]["with"]["ref"]
            == "${{ needs.windows-runtime-pack.outputs.source_sha }}"
        )
    for job in ("windows-msi-install", "windows-exe-install"):
        assert (
            jobs[job]["steps"][0]["with"]["ref"]
            == "${{ needs.windows-installers.outputs.source_sha }}"
        )


@pytest.mark.parametrize("repository", ["vetcoders/vibecrafted", "Loctree/vibecrafted"])
def test_receipt_accepts_both_product_homes(carriers, repository):
    assert (
        receipt(carriers, repository=repository)["workflow"]["repository"] == repository
    )


def test_receipt_refuses_a_foreign_repository(carriers):
    with pytest.raises(ValueError, match="invalid workflow identity"):
        receipt(carriers, repository="someone/vibecrafted")


def manifest_cli(carriers, *flags, use_ci=False):
    directory, public_key = carriers[:2]
    identity = [] if use_ci else [
        "--source-sha", SOURCE,
        "--terminal-sha", TERMINAL,
        "--frame-sha", FRAME,
        "--controller-sha", CONTROLLER,
        "--repository", "Loctree/vibecrafted",
        "--run-id", "1234",
        "--run-attempt", "1",
        "--request-id", "a" * 24,
        "--cold-install", "success",
        "--msi-install", "success",
        "--exe-install", "success",
    ]  # fmt: skip
    return subprocess.run(
        [
            sys.executable,
            release.__file__,
            "--directory",
            str(directory),
            "--public-key",
            str(public_key),
            *identity,
            *flags,
        ],
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.fixture
def signed_carriers(carriers, signing):
    directory, _, _, msi, exe = carriers
    ci_dir = directory / "ci"
    ci_dir.mkdir()
    ci_path = ci_dir / windows_signing.CI_RECEIPT_NAME
    ci_path.write_text(json.dumps(receipt(carriers)), encoding="utf-8")
    subprocess.run(
        [
            "openssl",
            "dgst",
            "-sha256",
            "-sign",
            str(signing[0]),
            "-out",
            f"{ci_path}.sig",
            str(ci_path),
        ],
        check=True,
        capture_output=True,
    )
    thumbprint = "AB" * 20
    timestamp_url = "https://timestamp.example"
    plan, artifacts = windows_signing.build_plan(directory, thumbprint, timestamp_url)
    plan["ci_release_receipt"] = {
        "path": ci_path.name,
        "sha256": windows_signing.sha256_file(ci_path),
        "bound": sorted((msi.name, exe.name)),
    }
    host_records = []
    for item in artifacts:
        path = item.path
        data = bytearray(path.read_bytes())
        if path.suffix == ".msi":
            data.extend("\x05DigitalSignature".encode("utf-16-le"))
        else:
            struct.pack_into("<II", data, 128 + 24 + 112 + 4 * 8, len(data), 1)
            data.extend(b"\0")
        path.write_bytes(data)
        checksum(path)
        host_records.append(
            {
                "name": item.name,
                "role": item.role,
                "sha256_before": item.sha256,
                "sha256_after": windows_signing.sha256_file(path),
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
    host = {
        "schema": windows_signing.HOST_RECEIPT_SCHEMA,
        "verified": True,
        "thumbprint": thumbprint,
        "timestamp_url": timestamp_url,
        "digest": "sha256",
        "timestamp_digest": "sha256",
        "artifacts": host_records,
    }
    (directory / windows_signing.HOST_RECEIPT_NAME).write_text(
        json.dumps(host), encoding="utf-8"
    )
    (directory / windows_signing.SUMS_NAME).write_text(
        "".join(f"{row['sha256_after']}  {row['name']}\n" for row in host_records),
        encoding="ascii",
    )
    path = directory / windows_signing.RECEIPT_NAME
    path.write_text(
        json.dumps(windows_signing.verify_output(plan, artifacts, directory)),
        encoding="utf-8",
    )
    return path, ci_path


def test_manifest_cli_publishes_verified_evidence_and_checks_ci_binding(
    carriers, signed_carriers
):
    path, ci_path = signed_carriers
    flags = (
        "--signing-receipt",
        str(path),
        "--require-authenticode",
        "--ci-manifest",
        str(ci_path),
    )
    result = manifest_cli(carriers, *flags, use_ci=True)
    assert result.returncode == 0, result.stderr
    output = carriers[0] / "windows-release.json"
    manifest = json.loads(output.read_text(encoding="utf-8"))
    assert manifest["authenticode"]["status"] == "verified"
    assert manifest["signing"]["authenticode"] == "verified"
    assert manifest["authenticode"][
        "ci_manifest_sha256"
    ] == windows_signing.sha256_file(ci_path)
    for role, installer in zip(("msi", "exe"), carriers[3:], strict=True):
        assert manifest[role]["sha256"] == windows_signing.sha256_file(installer)
        evidence = manifest["authenticode"]["artifacts"][installer.name]
        assert evidence["status"] == "Valid"
        assert evidence["subject"] == "CN=Fixture Publisher"
        assert evidence["thumbprint"] == "AB" * 20
        assert evidence["timestamp"] == {
            "protocol": "RFC3161",
            "authority": "CN=Fixture Timestamp Authority",
            "digest": "sha256",
        }
    checked = manifest_cli(
        carriers, *flags, "--check", "--source-sha", SOURCE, use_ci=True
    )
    assert checked.returncode == 0, checked.stderr
    manifest["authenticode"]["status"] = "unsigned"
    output.write_text(json.dumps(manifest), encoding="utf-8")
    checked = manifest_cli(carriers, *flags, "--check", use_ci=True)
    assert checked.returncode != 0
    assert "does not match the verified inputs" in checked.stderr


@pytest.mark.parametrize(
    ("defect", "error"),
    [
        ("hash", "hash or size mismatch"),
        ("coverage", "does not cover"),
        ("status", "does not attest Valid Authenticode"),
        ("timestamp", "missing RFC 3161 timestamp"),
        ("subject", "invalid Authenticode signer identity"),
        ("thumbprint", "invalid Authenticode signer identity"),
        ("legacy", "does not attest Valid Authenticode"),
    ],
)
def test_manifest_cli_refuses_invalid_receipt_even_without_require_flag(
    carriers, signed_carriers, defect, error
):
    path, _ = signed_carriers
    data = json.loads(path.read_text(encoding="utf-8"))
    row = data["artifacts"][-1]
    if defect == "hash":
        row["sha256_after"] = "a" * 64
    elif defect == "coverage":
        data["artifacts"].pop()
    elif defect == "legacy":
        row.pop("authenticode")
    elif defect in ("subject", "timestamp"):
        row["authenticode"].pop(defect)
    else:
        row["authenticode"][defect] = "invalid"
    path.write_text(json.dumps(data), encoding="utf-8")
    result = manifest_cli(carriers, "--signing-receipt", str(path))
    assert result.returncode != 0
    assert error in result.stderr
    assert not (carriers[0] / "windows-release.json").exists()


def test_manifest_cli_rejects_signed_installer_without_a_receipt(
    carriers, signed_carriers
):
    result = manifest_cli(carriers)
    assert result.returncode != 0
    assert "needs an Authenticode signing receipt" in result.stderr
    assert not (carriers[0] / "windows-release.json").exists()


def test_manifest_cli_requires_receipt_when_requested(carriers):
    result = manifest_cli(carriers, "--require-authenticode")
    assert result.returncode != 0
    assert "provide --signing-receipt" in result.stderr
    assert not (carriers[0] / "windows-release.json").exists()


def test_manifest_cli_writes_unsigned_state_only_in_unsigned_mode(carriers):
    result = manifest_cli(carriers)
    assert result.returncode == 0, result.stderr
    output = carriers[0] / "windows-release.json"
    assert json.loads(output.read_text(encoding="utf-8"))["authenticode"] == {
        "status": "unsigned"
    }


def test_manifest_cli_rejects_mismatched_ci_draft_hash(carriers, signed_carriers):
    path, ci_path = signed_carriers
    data = json.loads(path.read_text(encoding="utf-8"))
    data["artifacts"][0]["sha256_before"] = "a" * 64
    path.write_text(json.dumps(data), encoding="utf-8")
    result = manifest_cli(
        carriers,
        "--signing-receipt",
        str(path),
        "--ci-manifest",
        str(ci_path),
        use_ci=True,
    )
    assert result.returncode != 0
    assert "does not match the CI-attested unsigned bytes" in result.stderr
    assert not (carriers[0] / "windows-release.json").exists()


@pytest.mark.skipif(shutil.which("bash") is None, reason="publisher needs Bash")
def test_publisher_gate_checks_signed_manifest_and_refuses_changed_carrier(
    carriers, signed_carriers
):
    directory, public_key, _, msi, exe = carriers
    path, ci_path = signed_carriers
    result = manifest_cli(
        carriers,
        "--signing-receipt",
        str(path),
        "--ci-manifest",
        str(ci_path),
        use_ci=True,
    )
    assert result.returncode == 0, result.stderr

    root = Path(release.__file__).resolve().parents[1]
    script = (root / "scripts/publish-vibecrafted-release.sh").read_text(
        encoding="utf-8"
    )
    gate = script[
        script.index('WINDOWS_SIGNING_RECEIPT="$DIST/') : script.index(
            'RUN_ID="$(gh run list'
        )
    ]
    # Run the publisher's gate with a local interpreter for uv run python3.
    command = (
        "set -euo pipefail\n"
        'die() { printf "%s\\n" "$*" >&2; exit 1; }\n'
        'uv() { shift 2; "$TEST_PYTHON" "$@"; }\n'
        + gate
        + 'printf "%s\\n" "${WINDOWS_MANIFEST_ASSETS[@]}"'
    )
    shutil.copytree(ci_path.parent, directory / "windows-unsigned")
    env = {
        **os.environ,
        "TEST_PYTHON": sys.executable,
        "ROOT": str(root),
        "DIST": str(directory),
        "RUNTIME_PACK_PUBLIC_KEY": str(public_key),
        "WINDOWS_MSI_NAME": msi.name,
        "WINDOWS_EXE_NAME": exe.name,
        "HEAD_SHA": SOURCE,
        "VC_TERMINAL_SHA": TERMINAL,
        "VC_FRAME_SHA": FRAME,
        "VIBECRAFTED_REQUIRE_WINDOWS_AUTHENTICODE": "1",
    }
    checked = subprocess.run(
        ["bash", "-c", command],
        env=env,
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    assert checked.returncode == 0, checked.stderr
    assert checked.stdout.strip() == "windows-release.json"

    exe.write_bytes(exe.read_bytes() + b"changed after signing")
    checksum(exe)
    checked = subprocess.run(
        ["bash", "-c", command],
        env=env,
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    assert checked.returncode != 0
    assert "signing receipt hash or size mismatch" in checked.stderr

    path.unlink()
    checked = subprocess.run(
        ["bash", "-c", command],
        env=env,
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    assert checked.returncode != 0
    assert (
        "missing or non-regular release artifact: windows-signing-receipt.json"
        in checked.stderr
    )
