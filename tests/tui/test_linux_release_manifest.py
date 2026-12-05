"""Linux release receipt boundaries. Fabricated carriers never become a channel."""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import subprocess
import tarfile
from pathlib import Path

import pytest
import yaml

from scripts import linux_release_manifest as release

SOURCE = "1" * 40
TERMINAL = "2" * 40
FRAME = "3" * 40
CONTROLLER = "4" * 40
REQUEST = "a" * 24
GATES = {"ubuntu_native": "success", "debian_12": "success"}
INSTALL_LINUX_WORKFLOW = (
    Path(__file__).resolve().parents[2] / ".github/workflows/install-linux.yml"
)


@pytest.fixture(scope="module")
def signing(tmp_path_factory):
    directory = tmp_path_factory.mktemp("linux-receipt-test-key")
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
    )
    subprocess.run(
        ["openssl", "pkey", "-in", str(key), "-pubout", "-out", str(public)],
        check=True,
    )
    return key, public


def _sign(key: Path, path: Path) -> None:
    subprocess.run(
        [
            "openssl",
            "dgst",
            "-sha256",
            "-sign",
            str(key),
            "-out",
            f"{path}.sig",
            str(path),
        ],
        check=True,
    )


def _carrier(
    directory: Path,
    key: Path,
    *,
    platform: str = "linux-x64",
    extra_padding: int = 0,
) -> Path:
    architecture = "x64" if platform == "linux-x64" else "arm64"
    name = f"Vibecrafted_RuntimePack_4.6.0-20261124-{SOURCE[:8]}-{platform}.tar.gz"
    pack = directory / name
    provenance: dict[str, object] = {
        "schema": "io.vetcoders.vibecrafted.runtime-pack-provenance.v1",
        "version": "4.6.0",
        "platform": platform,
        "architecture": architecture,
        "carrier_basename": name,
        "source_revisions": {
            "vibecrafted": SOURCE,
            "vc-terminal": TERMINAL,
            "vc-frame": FRAME,
        },
    }
    if extra_padding > 0:
        provenance["padding"] = "x" * extra_padding
    body = json.dumps(provenance).encode()
    with tarfile.open(pack, "w:gz") as archive:
        member = tarfile.TarInfo("VibecraftedRuntime/runtime-pack-provenance.json")
        member.size = len(body)
        archive.addfile(member, io.BytesIO(body))
    digest = hashlib.sha256(pack.read_bytes()).hexdigest()
    Path(f"{pack}.sha256").write_text(f"{digest}  {pack.name}\n", encoding="ascii")
    _sign(key, pack)
    return pack


def _manifest(directory: Path, public: Path, **overrides):
    values = {
        "platform": "linux-x64",
        "source_sha": SOURCE,
        "terminal_sha": TERMINAL,
        "frame_sha": FRAME,
        "controller_sha": CONTROLLER,
        "repository": "vetcoders/vibecrafted",
        "run_id": 7,
        "run_attempt": 1,
        "request_id": REQUEST,
        "verification": GATES,
    }
    values.update(overrides)
    return release.build_manifest(directory, public, **values)


def test_product_signed_pack_becomes_a_linux_x64_receipt(signing, tmp_path):
    key, public = signing
    pack = _carrier(tmp_path, key)
    receipt = _manifest(tmp_path, public)
    assert receipt["schema"] == release.SCHEMA
    assert receipt["product"] == {
        "version": "4.6.0",
        "platform": "linux-x64",
        "architecture": "x64",
    }
    assert receipt["signing"] == {"runtime_pack": "product-key"}
    assert receipt["verification"] == GATES
    assert receipt["runtime_pack"]["path"] == pack.name
    assert receipt["workflow"] == {
        "repository": "vetcoders/vibecrafted",
        "run_id": 7,
        "run_attempt": 1,
        "controller_sha": CONTROLLER,
        "source_sha": SOURCE,
        "request_id": REQUEST,
    }


def test_rehearsal_key_and_failed_gate_are_refused(signing, tmp_path):
    key, public = signing
    _carrier(tmp_path, key)
    (tmp_path / "ci-signing.pub").write_text("rehearsal\n", encoding="ascii")
    with pytest.raises(ValueError, match="rehearsal"):
        _manifest(tmp_path, public)
    (tmp_path / "ci-signing.pub").unlink()
    with pytest.raises(ValueError, match="native Linux install"):
        _manifest(
            tmp_path,
            public,
            verification={"ubuntu_native": "success", "debian_12": "failure"},
        )


def test_wrong_key_and_wrong_repository_are_refused(signing, tmp_path):
    key, public = signing
    pack = _carrier(tmp_path, key)
    other = tmp_path / "other.key"
    subprocess.run(
        [
            "openssl",
            "genpkey",
            "-algorithm",
            "RSA",
            "-pkeyopt",
            "rsa_keygen_bits:2048",
            "-out",
            str(other),
        ],
        check=True,
    )
    Path(f"{pack}.sig").unlink()
    _sign(other, pack)
    with pytest.raises(ValueError, match="product key"):
        _manifest(tmp_path, public)
    Path(f"{pack}.sig").unlink()
    _sign(key, pack)
    with pytest.raises(ValueError, match="workflow identity"):
        _manifest(tmp_path, public, repository="someone/vibecrafted")
    assert (
        _manifest(tmp_path, public, repository="Loctree/vibecrafted")["workflow"][
            "repository"
        ]
        == "Loctree/vibecrafted"
    )


def test_install_linux_workflow_publishes_x64_and_keeps_arm64_optional():
    text = INSTALL_LINUX_WORKFLOW.read_text(encoding="utf-8")
    data = yaml.safe_load(text)
    dispatch = data[True]["workflow_dispatch"]["inputs"]
    assert dispatch["release_signing"]["default"] is True
    assert dispatch["include_arm64"]["default"] is False
    jobs = data["jobs"]
    release_job = jobs["linux-x64-release"]
    assert release_job["needs"] == [
        "linux-runtime-pack",
        "ubuntu-native",
        "debian-bookworm-container",
    ]
    assert "include_arm64" not in release_job["if"]
    assert "inputs.include_arm64" in jobs["linux-arm64-runtime-pack"]["if"]
    assert "secrets.VC_SIGNING_KEY" in text
    assert "scripts/build-linux-runtime-pack.sh" in text
    assert "build-linux-arm64-runtime-pack.sh" not in text
    assert "Vibecrafted_RuntimePack_linux-x64.tar.gz" in text
    assert "openssl dgst -sha256 -sign" in text
    assert "openssl dgst -sha256 -verify" in text
    assert "genpkey -algorithm RSA" in text
    assert "genpkey -algorithm ED25519" not in text
    assert "openssl pkeyutl -sign -rawin" not in text
    installer = (Path(__file__).resolve().parents[2] / "install.sh").read_text(
        encoding="utf-8"
    )
    # One refusal helper owns the copy; the channel path names its platform.
    assert (
        "No prebuilt Runtime Pack available for $platform on channel $ref" in installer
    )
    assert 'runtime_pack_unavailable_message "$channel_platform"' in installer
    # Linux x64 Runtime Pack provenance exceeded 2 MB once 4.6.1 added x9run/x9eval.
    assert "manifests[0].size > 16_000_000" in installer


def test_install_linux_jobs_use_only_the_event_checkout():
    workflow = yaml.safe_load(INSTALL_LINUX_WORKFLOW.read_text(encoding="utf-8"))
    assert workflow[True]["workflow_dispatch"]["inputs"]["source_ref"]["required"]
    for job in workflow["jobs"].values():
        checkouts = []
        for step in job["steps"]:
            if uses := step.get("uses"):
                assert re.search(r"@[0-9a-f]{40}$", uses)
                if uses.startswith("actions/checkout@"):
                    checkouts.append(step)
            if "VC_SOURCE_SHA" in step.get("env", {}):
                assert step["env"]["VC_SOURCE_SHA"] == "${{ github.sha }}"
        assert len(checkouts) == 1
        assert not {"ref", "repository"} & checkouts[0].get("with", {}).keys()
    for job_name in ("linux-x64-release", "linux-arm64-release"):
        steps = workflow["jobs"][job_name]["steps"]
        receipt_step = next(
            step
            for step in steps
            if "scripts/linux_release_manifest.py" in step.get("run", "")
        )
        assert receipt_step["env"]["VC_SOURCE_SHA"] == "${{ github.sha }}"
        assert receipt_step["env"]["VC_CONTROLLER_SHA"] == "${{ github.sha }}"
        assert (
            '--run-id "$GITHUB_RUN_ID" --run-attempt "$GITHUB_RUN_ATTEMPT"'
            in receipt_step["run"]
        )


@pytest.mark.parametrize("job_name", ["linux-runtime-pack", "linux-arm64-runtime-pack"])
@pytest.mark.parametrize("expected_sha", [SOURCE, CONTROLLER])
def test_install_linux_dispatch_checks_source_before_checkout(
    tmp_path, job_name, expected_sha
):
    workflow = yaml.safe_load(INSTALL_LINUX_WORKFLOW.read_text(encoding="utf-8"))
    validation, checkout, *_ = workflow["jobs"][job_name]["steps"]
    assert validation["env"]["VC_EXPECTED_SOURCE_SHA"] == "${{ inputs.source_ref }}"
    assert checkout["uses"].startswith("actions/checkout@")

    output = tmp_path / "github-output"
    result = subprocess.run(
        ["bash", "-c", validation["run"]],
        check=False,
        env={
            **os.environ,
            "GITHUB_EVENT_NAME": "workflow_dispatch",
            "GITHUB_REF_TYPE": "branch",
            "GITHUB_REPOSITORY": "Loctree/vibecrafted",
            "GITHUB_SHA": SOURCE,
            "GITHUB_OUTPUT": str(output),
            "VC_EXPECTED_SOURCE_SHA": expected_sha,
            "VC_REQUEST_TERMINAL": TERMINAL,
            "VC_REQUEST_FRAME": FRAME,
            "VC_REQUEST_ID": REQUEST,
            "VC_REQUEST_SIGNING": "true",
        },
        capture_output=True,
        text=True,
    )
    if expected_sha == SOURCE:
        assert result.returncode == 0, result.stderr
        assert f"request_id={REQUEST}\n" in output.read_text(encoding="utf-8")
    else:
        assert result.returncode == 1
        assert "must resolve to the requested product SHA" in result.stderr
        assert not output.exists()


def test_linux_release_manifest_accepts_over_2mb_provenance_and_caps_at_16mb(
    tmp_path, signing
):
    key, public = signing
    over_2mb_dir = tmp_path / "over-2mb"
    over_2mb_dir.mkdir()
    _carrier(over_2mb_dir, key, extra_padding=2_100_000)
    manifest = _manifest(over_2mb_dir, public)
    assert manifest["product"]["platform"] == "linux-x64"

    over_16mb_dir = tmp_path / "over-16mb"
    over_16mb_dir.mkdir()
    _carrier(over_16mb_dir, key, extra_padding=16_100_000)
    with pytest.raises(
        ValueError, match="missing or ambiguous Runtime Pack provenance"
    ):
        _manifest(over_16mb_dir, public)
