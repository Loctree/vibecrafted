#!/usr/bin/env python3
"""Bind native Windows carriers to one tested product source and workflow run."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import struct
import subprocess
import tarfile
from pathlib import Path

if __package__:
    from . import windows_signing
else:
    import windows_signing

SCHEMA = "io.vetcoders.vibecrafted.windows-release-output.v1"
_SHA = re.compile(r"[0-9a-f]{40}\Z")
# The product repository moved from vetcoders to Loctree; a receipt binds the
# repository the workflow actually ran in, and either home is the product.
PRODUCT_REPOSITORIES = frozenset({"Loctree/vibecrafted", "vetcoders/vibecrafted"})
_PACK = re.compile(
    r"Vibecrafted_RuntimePack_(\d+\.\d+\.\d+)-(\d{8})-([0-9a-f]{8})-win32-x64\.tar\.gz\Z"
)
_MSI_MAGIC = bytes.fromhex("d0cf11e0a1b11ae1")


def _regular(path: Path) -> None:
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"missing or non-regular release artifact: {path.name}")


def _record(path: Path) -> dict:
    _regular(path)
    with path.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    return {"path": path.name, "sha256": digest, "size": path.stat().st_size}


def _checksummed(path: Path) -> dict:
    record = _record(path)
    sidecar = Path(f"{path}.sha256")
    _regular(sidecar)
    if sidecar.stat().st_size > 4096:
        raise ValueError(f"oversized checksum: {sidecar.name}")
    raw = sidecar.read_bytes()
    if b"\r" in raw:
        raise ValueError(f"checksum contains CRLF line endings: {sidecar.name}")
    line = raw.decode("ascii").strip().split()
    if line != [record["sha256"], path.name]:
        raise ValueError(f"checksum mismatch: {path.name}")
    return record


def _one(directory: Path, pattern: str) -> Path:
    matches = list(directory.glob(pattern))
    if len(matches) != 1:
        raise ValueError(f"expected exactly one {pattern} artifact")
    _regular(matches[0])
    return matches[0]


def _native_carriers(msi: Path, exe: Path) -> None:
    with msi.open("rb") as stream:
        if stream.read(8) != _MSI_MAGIC:
            raise ValueError("MSI is not a native compound-file installer")
    with exe.open("rb") as stream:
        dos = stream.read(64)
        if len(dos) != 64 or dos[:2] != b"MZ":
            raise ValueError("EXE is not a native PE installer")
        offset = struct.unpack_from("<I", dos, 0x3C)[0]
        if not 64 <= offset <= exe.stat().st_size - 6:
            raise ValueError("invalid EXE PE offset")
        stream.seek(offset)
        pe = stream.read(6)
        # WiX 3 Burn may use an x86 bootstrapper around the x64 MSI/payload.
        if pe[:4] != b"PE\0\0" or struct.unpack_from("<H", pe, 4)[0] not in (
            0x014C,
            0x8664,
        ):
            raise ValueError("EXE has an unsupported PE machine")


def _authenticode(
    directory: Path,
    installers: list[dict],
    receipt_path: Path | None,
    required: bool,
    ci_hash: str | None,
) -> dict:
    if receipt_path is None:
        if required or ci_hash is not None:
            raise ValueError("--require-authenticode needs --signing-receipt")
        for installer in installers:
            if windows_signing.authenticode_present(directory / installer["path"]):
                raise ValueError(
                    f"{installer['path']} needs an Authenticode signing receipt"
                )
        return {"status": "unsigned"}

    _regular(receipt_path)
    receipt = windows_signing.validate_signing_receipt(
        json.loads(receipt_path.read_text(encoding="utf-8"))
    )
    rows = {row["name"]: row for row in receipt["artifacts"]}
    artifacts = {}
    for installer in installers:
        name = installer["path"]
        row = rows.get(name)
        if row is None:
            raise ValueError(f"signing receipt does not cover {name}")
        if (row["sha256_after"], row["size_after"]) != (
            installer["sha256"],
            installer["size"],
        ):
            raise ValueError(f"signing receipt hash or size mismatch for {name}")
        if not windows_signing.authenticode_present(directory / name):
            raise ValueError(f"{name} carries no Authenticode signature")
        evidence = row["authenticode"]
        artifacts[name] = {
            "status": evidence["status"],
            "subject": evidence["subject"],
            "thumbprint": evidence["thumbprint"],
            "sha256_before": row["sha256_before"],
            "timestamp": {
                "protocol": evidence["timestamp"]["protocol"],
                "authority": evidence["timestamp"]["authority"],
                "digest": receipt["timestamp_digest"],
            },
        }
    block = {
        "status": "verified",
        "recorded_at": receipt["signed_at"],
        "artifacts": artifacts,
    }
    if ci_hash is not None:
        if receipt.get("ci_release_receipt") != {
            "path": windows_signing.CI_RECEIPT_NAME,
            "sha256": ci_hash,
            "bound": sorted(artifacts),
        }:
            raise ValueError("signing receipt does not bind this CI Windows manifest")
        block["ci_manifest_sha256"] = ci_hash
    return block


def build_manifest(
    directory: Path,
    public_key: Path,
    *,
    source_sha: str,
    terminal_sha: str,
    frame_sha: str,
    controller_sha: str,
    repository: str,
    run_id: int,
    run_attempt: int,
    request_id: str,
    verification: dict[str, str],
    signing_receipt: Path | None = None,
    require_authenticode: bool = False,
    ci_manifest_sha256: str | None = None,
) -> dict:
    for value in (source_sha, terminal_sha, frame_sha, controller_sha):
        if not _SHA.fullmatch(value):
            raise ValueError("release revisions must be full lowercase Git SHAs")
    if repository not in PRODUCT_REPOSITORIES or run_id < 1 or run_attempt < 1:
        raise ValueError("invalid workflow identity")
    if not re.fullmatch(r"[0-9a-f]{24}", request_id):
        raise ValueError("release request_id must be 24 lowercase hex characters")
    if verification != {
        "cold_install": "success",
        "msi_install": "success",
        "exe_install": "success",
    }:
        raise ValueError("all three native install/doctor/uninstall jobs must succeed")
    if any(directory.glob("*.rehearsal.*")) or (directory / "ci-signing.pub").exists():
        raise ValueError("rehearsal signing material cannot enter a release")
    pack = _one(directory, "Vibecrafted_RuntimePack_*-win32-x64.tar.gz")
    match = _PACK.fullmatch(pack.name)
    if not match or match[3] != source_sha[:8]:
        raise ValueError("Windows Runtime Pack name disagrees with product source")
    version = match[1]
    release_date = match[2]
    msi = _one(
        directory,
        f"Vibecrafted_{version}-{release_date}-{source_sha[:8]}-windows-x64.msi",
    )
    exe = _one(
        directory,
        f"Vibecrafted_{version}-{release_date}-{source_sha[:8]}-windows-x64.exe",
    )
    records = {
        name: _checksummed(path)
        for name, path in (("runtime_pack", pack), ("msi", msi), ("exe", exe))
    }
    _native_carriers(msi, exe)
    authenticode = _authenticode(
        directory,
        [records["msi"], records["exe"]],
        signing_receipt,
        require_authenticode,
        ci_manifest_sha256,
    )
    signature = Path(f"{pack}.sig")
    _regular(signature)
    _regular(public_key)
    result = subprocess.run(
        [
            "openssl",
            "dgst",
            "-sha256",
            "-verify",
            str(public_key),
            "-signature",
            str(signature),
            str(pack),
        ],
        capture_output=True,
        check=False,
    )
    if result.returncode:
        raise ValueError("Windows Runtime Pack is not signed by the product key")
    with tarfile.open(pack, "r:gz") as archive:
        manifests = [
            member
            for member in archive
            if member.name == "VibecraftedRuntime/runtime-pack-provenance.json"
        ]
        if (
            len(manifests) != 1
            or not manifests[0].isfile()
            or not 0 < manifests[0].size <= 16_000_000
        ):
            raise ValueError("missing or ambiguous Runtime Pack provenance")
        provenance = json.load(archive.extractfile(manifests[0]))
    expected = {
        "vibecrafted": source_sha,
        "vc-terminal": terminal_sha,
        "vc-frame": frame_sha,
    }
    if (
        not isinstance(provenance, dict)
        or provenance.get("schema")
        != "io.vetcoders.vibecrafted.runtime-pack-provenance.v1"
        or provenance.get("source_revisions") != expected
        or provenance.get("platform") != "win32-x64"
        or provenance.get("architecture") != "x64"
        or provenance.get("carrier_basename") != pack.name
        or provenance.get("version") not in (version, f"{version}+g{source_sha[:8]}")
    ):
        raise ValueError(
            "Windows Runtime Pack provenance disagrees with the release request"
        )
    return {
        "schema": SCHEMA,
        "product": {"version": version, "platform": "win32-x64", "architecture": "x64"},
        "source_revisions": expected,
        **records,
        "workflow": {
            "repository": repository,
            "run_id": run_id,
            "run_attempt": run_attempt,
            "controller_sha": controller_sha,
            "source_sha": source_sha,
            "request_id": request_id,
        },
        "verification": verification,
        "signing": {
            "runtime_pack": "product-key",
            "authenticode": authenticode["status"],
        },
        "authenticode": authenticode,
    }


def _read_ci_manifest(path: Path, public_key: Path) -> tuple[dict, str]:
    signature = Path(f"{path}.sig")
    for candidate in (path, signature, public_key):
        _regular(candidate)
    raw = path.read_bytes()
    result = subprocess.run(
        [
            "openssl",
            "dgst",
            "-sha256",
            "-verify",
            str(public_key),
            "-signature",
            str(signature),
        ],
        input=raw,
        capture_output=True,
        check=False,
    )
    if result.returncode:
        raise ValueError("CI Windows manifest is not signed by the product key")
    ci = json.loads(raw)
    if (
        not isinstance(ci, dict)
        or ci.get("schema") != SCHEMA
        or ci.get("signing")
        != {"runtime_pack": "product-key", "authenticode": "unsigned"}
    ):
        raise ValueError("expected an unsigned-draft CI Windows manifest")
    return ci, hashlib.sha256(raw).hexdigest()


def _bind_ci_manifest(manifest: dict, ci: dict) -> None:
    artifacts = manifest["authenticode"]["artifacts"]
    for key in (
        "product",
        "source_revisions",
        "runtime_pack",
        "workflow",
        "verification",
    ):
        if manifest[key] != ci[key]:
            raise ValueError(f"{key} disagrees with the CI Windows manifest")
    for role in ("msi", "exe"):
        name = manifest[role]["path"]
        if (
            ci[role]["path"] != name
            or ci[role]["sha256"] != artifacts[name]["sha256_before"]
        ):
            raise ValueError(f"{name} does not match the CI-attested unsigned bytes")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", required=True, type=Path)
    parser.add_argument("--public-key", required=True, type=Path)
    for name in (
        "source-sha",
        "terminal-sha",
        "frame-sha",
        "controller-sha",
        "repository",
        "request-id",
    ):
        parser.add_argument(f"--{name}")
    parser.add_argument("--run-id", type=int)
    parser.add_argument("--run-attempt", type=int)
    for name in ("cold-install", "msi-install", "exe-install"):
        parser.add_argument(f"--{name}")
    parser.add_argument("--signing-receipt", type=Path)
    parser.add_argument("--require-authenticode", action="store_true")
    parser.add_argument(
        "--ci-manifest", type=Path, help="product-key signed CI draft manifest"
    )
    parser.add_argument(
        "--check", action="store_true", help="verify an existing manifest"
    )
    args = parser.parse_args()
    try:
        if (args.require_authenticode or args.ci_manifest) and not args.signing_receipt:
            raise ValueError("Authenticode required: provide --signing-receipt")
        identity = {
            key: getattr(args, key)
            for key in (
                "source_sha",
                "terminal_sha",
                "frame_sha",
                "controller_sha",
                "repository",
                "run_id",
                "run_attempt",
                "request_id",
            )
        }
        verification = {
            key: getattr(args, key)
            for key in ("cold_install", "msi_install", "exe_install")
        }
        ci = None
        ci_hash = None
        if args.ci_manifest:
            ci, ci_hash = _read_ci_manifest(args.ci_manifest, args.public_key)
            revisions = ci["source_revisions"]
            ci_identity = {
                **ci["workflow"],
                "terminal_sha": revisions["vc-terminal"],
                "frame_sha": revisions["vc-frame"],
            }
            for key, expected in (identity | verification).items():
                observed = (ci_identity | ci["verification"])[key]
                if expected is not None and observed != expected:
                    raise ValueError(f"{key} disagrees with the CI Windows manifest")
            identity = {key: ci_identity[key] for key in identity}
            verification = ci["verification"]
        elif missing := [
            key for key, value in (identity | verification).items() if value is None
        ]:
            parser.error(
                "missing " + ", ".join("--" + key.replace("_", "-") for key in missing)
            )
        manifest = build_manifest(
            args.directory,
            args.public_key,
            **identity,
            verification=verification,
            signing_receipt=args.signing_receipt,
            require_authenticode=args.require_authenticode,
            ci_manifest_sha256=ci_hash,
        )
        if ci is not None:
            _bind_ci_manifest(manifest, ci)
        output = args.directory / "windows-release.json"
        if args.check:
            _regular(output)
            if json.loads(output.read_text(encoding="utf-8")) != manifest:
                raise ValueError(
                    "Windows release manifest does not match the verified inputs"
                )
        elif output.exists() or output.is_symlink():
            raise ValueError("release receipt already exists")
        else:
            with output.open("x", encoding="utf-8") as stream:
                stream.write(json.dumps(manifest, sort_keys=True, indent=2) + "\n")
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        tarfile.TarError,
        windows_signing.SigningError,
    ) as exc:
        parser.exit(1, f"Windows release refused: {exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
