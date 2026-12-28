"""Loctree, AICX, vc-frame, PRView and ScreenScribe come from their own channels.

npm carries @loctree/loctree and @loctree/aicx, GitHub releases carry
Loctree/vc-frame and vetcoders/prview-rs, PyPI carries screenscribe. The
Runtime Pack carried pinned copies from before those channels existed; agents
never resolved them (runtime_paths.agent_tool_search_path strips the
generation bin), so they only lagged their channels and blocked the platforms
the channels do not publish. vc-frame left the pack with Vibecrafted 4.6.0.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import plistlib
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path

import pytest
from vibecrafted_core import runtime_pack_contract

from tests._apple_trust_fixture import doubled_products_source

REPO_ROOT = Path(__file__).resolve().parents[2]
INSTALLER = REPO_ROOT / "scripts/install-foundations.sh"

BUILDERS = (
    "scripts/build-vibecrafted-release.sh",
    "scripts/build-linux-arm64-runtime-pack.sh",
    "scripts/build-windows-x64-runtime-pack.ps1",
)


def _executable(path: Path, body: str = "#!/bin/sh\nexit 0\n") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)
    return path


def _run_installer(
    tmp_path: Path, *targets: str, path: list[Path], **extra: str
) -> subprocess.CompletedProcess[str]:
    env = {
        "HOME": str(tmp_path / "home"),
        "PATH": ":".join([*map(str, path), "/usr/bin", "/bin", "/usr/sbin", "/sbin"]),
        "TMPDIR": str(tmp_path),
        # No test reaches GitHub: a missing uv falls back to pipx unless a test
        # stages its own uv release.
        "UV_RELEASE_BASE": f"file://{tmp_path / 'no-uv-release'}",
        **extra,
    }
    return subprocess.run(
        ["bash", str(INSTALLER), *targets],
        cwd=REPO_ROOT,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )


@pytest.fixture(params=["public-defaults", "private-overrides"])
def channel_env(tmp_path: Path, request) -> dict[str, str]:
    if request.param == "public-defaults":
        return {}
    npm_config = tmp_path / "private.npmrc"
    npm_config.write_text("@loctree:registry=https://npm.example.invalid/\n")
    uv_config = tmp_path / "uv.toml"
    uv_config.write_text('[[index]]\nurl = "https://uv.example.invalid/simple"\n')
    pip_config = tmp_path / "pip.conf"
    pip_config.write_text(
        "[global]\nextra-index-url=https://pip.example.invalid/simple\n"
    )
    return {
        "NPM_CONFIG_REGISTRY": "https://npm.example.invalid/",
        "NPM_CONFIG_USERCONFIG": str(npm_config),
        "UV_CONFIG_FILE": str(uv_config),
        "UV_INDEX": "https://uv.example.invalid/simple",
        "UV_EXTRA_INDEX_URL": "https://uv-extra.example.invalid/simple",
        "UV_FIND_LINKS": "https://uv-wheels.example.invalid/",
        "PIP_CONFIG_FILE": str(pip_config),
        "PIP_INDEX_URL": "https://pip.example.invalid/simple",
        "PIP_EXTRA_INDEX_URL": "https://pip-extra.example.invalid/simple",
        "PIP_FIND_LINKS": "https://pip-wheels.example.invalid/",
    }


# --- the pack carries none of them -------------------------------------------


def test_the_pack_staging_of_channel_tools_is_gone() -> None:
    for retired in (
        "scripts/stage-runtime-foundations.sh",
        "scripts/lib/darwin-relocate-openssl.sh",
        "scripts/lib/published-foundation-digests.json",
    ):
        assert not (REPO_ROOT / retired).exists(), retired
    for builder in BUILDERS:
        text = (REPO_ROOT / builder).read_text(encoding="utf-8")
        for token in (
            "stage-runtime-foundations",
            "screenscribe==",
            "npm pack",
            "@loctree/",
            "prview-rs/releases",
        ):
            assert token not in text, (builder, token)
    for builder in BUILDERS[:2]:
        text = (REPO_ROOT / builder).read_text(encoding="utf-8")
        assert "runtime_pack_contract write-foundations" in text, builder


def _payload(root: Path) -> Path:
    for name in sorted(runtime_pack_contract.REQUIRED_FOUNDATION_EXECUTABLES):
        _executable(root / "bin" / name)
    return root


def test_write_foundations_records_only_the_packs_own_executables(
    tmp_path: Path,
) -> None:
    root = _payload(tmp_path / "runtime")

    manifest = runtime_pack_contract.write_runtime_foundations(root)

    assert set(manifest["files"]) == set(
        runtime_pack_contract.REQUIRED_FOUNDATION_EXECUTABLES
    )
    for field in ("versions", "source_revisions", "source_archives", "licenses"):
        assert manifest[field] == {}


@pytest.mark.parametrize(
    "carried",
    [
        "bin/loct",
        "bin/aicx-mcp",
        "bin/prview.exe",
        "libexec/prview",
        "python-site/screenscribe",
    ],
)
def test_the_pack_contract_refuses_a_carried_channel_tool(
    tmp_path: Path, carried: str
) -> None:
    root = _payload(tmp_path / "runtime")
    target = root / carried
    if carried.startswith("python-site/"):
        target.mkdir(parents=True)
    else:
        _executable(target)

    with pytest.raises(
        runtime_pack_contract.RuntimePackContractError,
        match="carries tools that ship through their own channel",
    ):
        runtime_pack_contract.write_runtime_foundations(root)


def test_no_platform_inventory_lists_a_channel_tool() -> None:
    channel = runtime_pack_contract.CHANNEL_FOUNDATION_EXECUTABLES
    assert channel == {
        "aicx",
        "aicx-mcp",
        "loct",
        "loctree",
        "loctree-lsp",
        "loctree-mcp",
        "prview",
        "screenscribe",
    }
    for inventory in (
        runtime_pack_contract.REQUIRED_FOUNDATION_EXECUTABLES,
        runtime_pack_contract.LINUX_EXECUTABLES,
        runtime_pack_contract.WINDOWS_X64_MANDATORY_EXECUTABLES,
        runtime_pack_contract.WINDOWS_X64_OPTIONAL_EXECUTABLES,
        frozenset(runtime_pack_contract.WINDOWS_X64_CLASSIFICATIONS),
    ):
        assert not inventory & channel


# --- the installer takes each from its channel --------------------------------


def test_make_install_asks_every_channel() -> None:
    makefile = (REPO_ROOT / "Makefile").read_text(encoding="utf-8")
    installer = INSTALLER.read_text(encoding="utf-8")

    assert "scripts/install-foundations.sh loctree aicx prview screenscribe" in makefile
    assert 'LOCTREE_NPM_PACKAGE="@loctree/loctree"' in installer
    assert 'AICX_NPM_PACKAGE="@loctree/aicx"' in installer
    assert "https://github.com/$PRVIEW_REPO/releases/latest/download" in installer
    assert 'PRVIEW_REPO="vetcoders/prview-rs"' in installer
    assert 'SCREENSCRIBE_PACKAGE="screenscribe"' in installer
    for gone in ("loct.io/install.sh", "stage-runtime-foundations", "cargo install"):
        assert gone not in installer


def _fake_node_and_npm(fake_bin: Path, prefix: Path, capture: Path) -> None:
    _executable(fake_bin / "node")
    _executable(
        fake_bin / "npm",
        "#!/bin/sh\n"
        "set -eu\n"
        'if [ "$1 $2" = "prefix -g" ]; then printf "%s\\n" "${AMBIENT_PREFIX:-$(dirname "$NPM_PREFIX_BIN")}"; exit 0; fi\n'
        'printf "%s\\n" "$*" >> "$NPM_CAPTURE"\n'
        'case "$3" in\n'
        '  @loctree/loctree) names="loct loctree loctree-mcp loctree-lsp" ;;\n'
        '  @loctree/aicx) names="aicx aicx-mcp" ;;\n'
        "  *) exit 1 ;;\n"
        "esac\n"
        "for name in $names; do\n"
        '  printf "#!/bin/sh\\nexit 0\\n" > "$NPM_PREFIX_BIN/$name"\n'
        '  chmod +x "$NPM_PREFIX_BIN/$name"\n'
        "done\n",
    )
    prefix.mkdir(parents=True, exist_ok=True)


def test_loctree_and_aicx_install_from_npm_when_missing(
    tmp_path: Path, channel_env: dict[str, str]
) -> None:
    fake_bin = tmp_path / "bin"
    npm_bin = tmp_path / "npm-prefix/bin"
    capture = tmp_path / "npm-args.txt"
    _fake_node_and_npm(fake_bin, npm_bin, capture)

    # npm's global bin is on PATH, as it is for a real npm prefix.
    result = _run_installer(
        tmp_path,
        "loctree",
        "aicx",
        path=[npm_bin, fake_bin],
        NPM_CAPTURE=str(capture),
        NPM_PREFIX_BIN=str(npm_bin),
        REQUIRE_FOUNDATIONS="1",
        **channel_env,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    calls = capture.read_text(encoding="utf-8").splitlines()
    for package in ("@loctree/loctree", "@loctree/aicx"):
        assert (
            f"install -g {package} --registry=https://registry.npmjs.org "
            "--@loctree:registry=https://registry.npmjs.org"
        ) in calls


@pytest.mark.parametrize(
    "target,names",
    [("aicx", ("aicx", "aicx-mcp")), ("loctree", ("loct", "loctree", "loctree-mcp"))],
)
def test_npm_install_rechecks_new_executables_after_broken_legacy_shims(
    tmp_path: Path, target: str, names: tuple[str, ...]
) -> None:
    fake_bin = tmp_path / "bin"
    npm_bin = tmp_path / "npm-prefix/bin"
    legacy_bin = tmp_path / "legacy-bin"
    capture = tmp_path / "npm-args.txt"
    _fake_node_and_npm(fake_bin, npm_bin, capture)
    legacy_bytes = "#!/bin/sh\nexit 19\n"
    for name in names:
        _executable(legacy_bin / name, legacy_bytes)

    # The first lookup executes and caches the broken shim. npm creates a
    # working own-channel binary earlier on PATH during this same Bash process.
    result = _run_installer(
        tmp_path,
        target,
        path=[npm_bin, legacy_bin, fake_bin],
        NPM_CAPTURE=str(capture),
        NPM_PREFIX_BIN=str(npm_bin),
        REQUIRE_FOUNDATIONS="1",
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert capture.exists()
    for name in names:
        assert (legacy_bin / name).read_text() == legacy_bytes
        assert (
            subprocess.run([str(npm_bin / name), "--version"], check=False).returncode
            == 0
        )


def test_private_npm_prefix_resolves_broken_ambient_shims(tmp_path: Path) -> None:
    fake_bin = tmp_path / "bin"
    private_bin = tmp_path / "home/.vibecrafted/tools/node/bin"
    legacy_bin = tmp_path / "legacy-bin"
    user_bin = tmp_path / "user-bin"
    capture = tmp_path / "npm-args.txt"
    user_tools = tmp_path / "user-tools.txt"
    ambient_prefix = tmp_path / "unwritable-prefix"
    ambient_prefix.write_text("unavailable shared prefix\n")
    _fake_node_and_npm(fake_bin, private_bin, capture)
    _executable(legacy_bin / "loct", "#!/bin/sh\nexit 19\n")
    _executable(legacy_bin / "loctree", "#!/bin/sh\nexit 19\n")
    _executable(legacy_bin / "loctree-mcp", "#!/bin/sh\nexit 19\n")
    for name in ("loctree", "loctree-mcp"):
        _executable(
            user_bin / name,
            f"#!/bin/sh\nprintf '{name}\\n' >> \"$USER_TOOL_LOG\"\nexit 0\n",
        )
    result = _run_installer(
        tmp_path,
        "loctree",
        path=[legacy_bin, user_bin, fake_bin],
        AMBIENT_PREFIX=str(ambient_prefix),
        NPM_CAPTURE=str(capture),
        NPM_PREFIX_BIN=str(private_bin),
        USER_TOOL_LOG=str(user_tools),
        REQUIRE_FOUNDATIONS="1",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert (private_bin / "loct").is_file()
    assert capture.exists()
    assert user_tools.read_text().splitlines().count("loctree") >= 2
    assert user_tools.read_text().splitlines().count("loctree-mcp") >= 2


@pytest.mark.parametrize("ambient_writable", [False, True])
def test_npm_uses_writable_prefix_without_changing_user_configuration(
    tmp_path: Path, ambient_writable: bool
) -> None:
    fake_bin = tmp_path / "bin"
    ambient = tmp_path / "ambient-prefix"
    if ambient_writable:
        (ambient / "bin").mkdir(parents=True)
    else:
        ambient.write_text("unavailable shared prefix\n")
    config = tmp_path / "user.npmrc"
    original_config = "registry=https://private.example.invalid/\n"
    config.write_text(original_config)
    capture = tmp_path / "npm-args.txt"
    _executable(fake_bin / "node")
    _executable(
        fake_bin / "npm",
        "#!/bin/sh\nset -eu\n"
        'if [ "$1 $2" = "prefix -g" ]; then printf "%s\\n" "$AMBIENT_PREFIX"; exit 0; fi\n'
        'printf "%s\\n" "$*" >> "$NPM_CAPTURE"\n'
        'test "$1 $2 $3" = "install -g @loctree/aicx" || exit 20\n'
        'selected="$AMBIENT_PREFIX"\n'
        'while [ "$#" -gt 0 ]; do if [ "$1" = --prefix ]; then shift; selected="$1"; fi; shift; done\n'
        'mkdir -p "$selected/bin"\n'
        'for name in aicx aicx-mcp; do printf "#!/bin/sh\\nexit 0\\n" > "$selected/bin/$name"; chmod +x "$selected/bin/$name"; done\n',
    )
    crafted = tmp_path / "home/.vibecrafted"
    result = _run_installer(
        tmp_path,
        "aicx",
        path=[ambient / "bin", fake_bin],
        VIBECRAFTED_HOME=str(crafted),
        AMBIENT_PREFIX=str(ambient),
        NPM_CAPTURE=str(capture),
        NPM_CONFIG_USERCONFIG=str(config),
        REQUIRE_FOUNDATIONS="1",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert config.read_text() == original_config
    expected = ambient if ambient_writable else crafted / "tools/node"
    assert (expected / "bin/aicx").is_file()
    assert ("--prefix" in capture.read_text()) is (not ambient_writable)
    if not ambient_writable:
        assert ambient.read_text() == "unavailable shared prefix\n"


def test_a_working_foundation_is_left_exactly_as_the_user_installed_it(
    tmp_path: Path,
) -> None:
    fake_bin = tmp_path / "bin"
    capture = tmp_path / "npm-args.txt"
    for name in ("loct", "loctree", "loctree-mcp", "aicx", "aicx-mcp"):
        _executable(fake_bin / name)
    _executable(fake_bin / "node")
    _executable(fake_bin / "npm", '#!/bin/sh\necho "$*" >> "$NPM_CAPTURE"\n')

    result = _run_installer(
        tmp_path,
        "loctree",
        "aicx",
        path=[fake_bin],
        NPM_CAPTURE=str(capture),
        REQUIRE_FOUNDATIONS="1",
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert not capture.exists()


def _prview_release(
    tmp_path: Path,
    *,
    target: str | None = None,
    checksum: str | None = None,
    member: str = "prview",
) -> str:
    """A file:// release directory shaped like vetcoders/prview-rs releases."""
    if target is None:
        target = {
            ("Darwin", "arm64"): "aarch64-apple-darwin",
            ("Linux", "x86_64"): "x86_64-unknown-linux-gnu",
            ("Linux", "aarch64"): "aarch64-unknown-linux-musl",
            ("Linux", "arm64"): "aarch64-unknown-linux-musl",
        }.get((platform.system(), platform.machine()), "unpublished-host")
    release = tmp_path / "release"
    staged = tmp_path / "staged"
    _executable(
        staged / "prview",
        '#!/bin/sh\n[ "$#" -eq 1 ] && [ "$1" = --version ] || exit 1\n'
        "echo 'prview 0.0.0-test'\n",
    )
    release.mkdir()
    asset = release / f"prview-{target}.tar.gz"
    with tarfile.open(asset, "w:gz") as archive:
        archive.add(staged / "prview", arcname=member)
    digest = checksum or hashlib.sha256(asset.read_bytes()).hexdigest()
    (release / "SHA256SUMS").write_text(f"{digest}  {asset.name}\n", encoding="utf-8")
    return target


def test_a_prview_asset_that_misses_its_sha256sums_is_refused(tmp_path: Path) -> None:
    target = _prview_release(tmp_path, checksum="0" * 64)

    result = _run_installer(
        tmp_path,
        "prview",
        path=[tmp_path / "bin"],
        PRVIEW_RELEASE_BASE=f"file://{tmp_path / 'release'}",
    )
    output = result.stdout + result.stderr

    assert not (tmp_path / "home/.local/bin/prview").exists()
    if target == "unpublished-host":
        assert "publishes no GitHub release asset" in output
    else:
        assert "does not match the release SHA256SUMS" in output


def test_prview_cannot_bypass_its_public_channel_with_a_bundled_copy(
    tmp_path: Path,
) -> None:
    target = _prview_release(tmp_path, checksum="0" * 64)
    bundled = tmp_path / "bundled"
    _executable(bundled / "prview", "#!/bin/sh\necho 'unverified bundled prview'\n")
    runtime_bin = tmp_path / "runtime/bin"

    result = _run_installer(
        tmp_path,
        "prview",
        path=[tmp_path / "bin"],
        VIBECRAFTED_BUNDLED_BIN=str(bundled),
        VIBECRAFTED_BIN=str(runtime_bin),
        PRVIEW_RELEASE_BASE=f"file://{tmp_path / 'release'}",
        REQUIRE_FOUNDATIONS="1",
    )

    assert not (runtime_bin / "prview").exists()
    assert not (tmp_path / "home/.local/bin/prview").exists()
    assert result.returncode == 1
    if target != "unpublished-host":
        assert "does not match the release SHA256SUMS" in result.stdout + result.stderr


def test_a_matching_prview_asset_still_needs_the_publishers_signature_on_macos(
    tmp_path: Path,
) -> None:
    target = _prview_release(tmp_path)

    result = _run_installer(
        tmp_path,
        "prview",
        path=[tmp_path / "bin"],
        PRVIEW_RELEASE_BASE=f"file://{tmp_path / 'release'}",
    )
    output = result.stdout + result.stderr
    installed = tmp_path / "home/.local/bin/prview"

    if target == "aarch64-apple-darwin":
        assert "is not signed by Developer ID team MW223P3NPX" in output
        assert not installed.exists()
    elif target in {"x86_64-unknown-linux-gnu", "aarch64-unknown-linux-musl"}:
        assert installed.is_file(), output
        assert "Installed prview 0.0.0-test from GitHub releases" in output
    else:
        assert "publishes no GitHub release asset" in output


def test_prview_never_overwrites_another_install_in_the_launcher_bin(
    tmp_path: Path,
) -> None:
    target = _prview_release(tmp_path)
    broken = _executable(tmp_path / "home/.local/bin/prview", "#!/bin/sh\nexit 3\n")

    result = _run_installer(
        tmp_path,
        "prview",
        path=[tmp_path / "bin"],
        PRVIEW_RELEASE_BASE=f"file://{tmp_path / 'release'}",
    )

    assert broken.read_text(encoding="utf-8") == "#!/bin/sh\nexit 3\n"
    if target != "unpublished-host":
        assert (
            "exists but does not run; not overwriting" in result.stdout + result.stderr
        )


@pytest.fixture(params=["aarch64", "arm64"])
def linux_arm64_path(tmp_path: Path, request: pytest.FixtureRequest) -> list[Path]:
    fake_bin = tmp_path / "bin"
    _executable(
        fake_bin / "uname",
        "#!/bin/sh\n"
        'case "$1" in\n'
        "  -s) echo Linux ;;\n"
        f"  -m) echo {request.param} ;;\n"
        "  *) exit 2 ;;\n"
        "esac\n",
    )
    return [fake_bin]


def test_prview_linux_arm64_installs_musl_release(
    tmp_path: Path, linux_arm64_path: list[Path]
) -> None:
    # This release has only the musl archive, so a different target fails to download.
    _prview_release(tmp_path, target="aarch64-unknown-linux-musl")

    result = _run_installer(
        tmp_path,
        "prview",
        path=linux_arm64_path,
        PRVIEW_RELEASE_BASE=(tmp_path / "release").as_uri(),
        REQUIRE_FOUNDATIONS="1",
    )

    assert result.returncode == 0, result.stdout + result.stderr
    installed = tmp_path / "home/.local/bin/prview"
    version = subprocess.run(
        [str(installed), "--version"], capture_output=True, text=True, check=True
    )
    assert version.stdout == "prview 0.0.0-test\n"


@pytest.mark.parametrize(
    "checksum,member,diagnostic",
    [
        pytest.param(
            "0" * 64, "prview", "does not match the release SHA256SUMS", id="checksum"
        ),
        pytest.param(None, "subdir/prview", "carries no prview binary", id="nested"),
    ],
)
def test_prview_linux_arm64_refuses_invalid_musl_release(
    tmp_path: Path,
    linux_arm64_path: list[Path],
    checksum: str | None,
    member: str,
    diagnostic: str,
) -> None:
    _prview_release(
        tmp_path, target="aarch64-unknown-linux-musl", checksum=checksum, member=member
    )

    result = _run_installer(
        tmp_path,
        "prview",
        path=linux_arm64_path,
        PRVIEW_RELEASE_BASE=(tmp_path / "release").as_uri(),
        REQUIRE_FOUNDATIONS="1",
    )

    assert result.returncode != 0, result.stdout + result.stderr
    assert f"prview-aarch64-unknown-linux-musl.tar.gz {diagnostic}" in result.stderr
    assert not (tmp_path / "home/.local/bin/prview").exists()


# --- vc-frame from its own GitHub release ---------------------------------------


def _pinned_version(component: str) -> str:
    components = json.loads(
        (REPO_ROOT / "config/source-components.json").read_text(encoding="utf-8")
    )
    return components["components"][component]["version"]


def _pinned_frame_version() -> str:
    return _pinned_version("vc-frame")


def _vcframe_release(
    tmp_path: Path, *, checksum: str | None = None, version: str | None = None
) -> str:
    """A file:// release directory shaped like Loctree/vc-frame releases."""
    target = {
        ("Darwin", "arm64"): "aarch64-apple-darwin",
        ("Darwin", "x86_64"): "x86_64-apple-darwin",
        ("Linux", "x86_64"): "x86_64-unknown-linux-musl",
        ("Linux", "aarch64"): "aarch64-unknown-linux-musl",
    }.get((platform.system(), platform.machine()), "unpublished-host")
    release = tmp_path / "frame-release"
    staged = tmp_path / "frame-staged"
    reported = version or _pinned_frame_version()
    _executable(staged / "vc-frame", f"#!/bin/sh\necho 'vc-frame {reported}'\n")
    release.mkdir()
    asset = release / f"vc-frame-{target}.tar.gz"
    with tarfile.open(asset, "w:gz") as archive:
        archive.add(staged / "vc-frame", arcname="vc-frame")
    digest = checksum or hashlib.sha256(asset.read_bytes()).hexdigest()
    (release / f"{asset.name}.sha256").write_text(
        f"{digest}  {asset.name}\n", encoding="utf-8"
    )
    return target


def _run_frame_installer(
    tmp_path: Path, path: list[Path] | None = None, **extra: str
) -> subprocess.CompletedProcess[str]:
    return _run_installer(
        tmp_path,
        "vc-frame",
        path=path or [tmp_path / "bin"],
        VCFRAME_RELEASE_BASE=f"file://{tmp_path / 'frame-release'}",
        **extra,
    )


def _frame_store(tmp_path: Path) -> Path:
    return tmp_path / "home/.local/share/vc-frame"


def _trusting(tmp_path: Path, *frames: Path) -> dict[str, str]:
    """Run the installer against a resolver that trusts these fixture frames.

    On macOS the resolver admits a PATH ``vc-frame`` only with the Developer ID
    signature; unsigned fixture scripts would never reach the branch a test
    names. Only the listed paths are trusted; any other meets ``codesign``.
    """
    source = doubled_products_source(tmp_path / "trusted-source", trusted=frames)
    return {"VIBECRAFTED_SOURCE": str(source)}


def _last_stderr_line(result: subprocess.CompletedProcess[str]) -> str:
    lines = [line for line in result.stderr.splitlines() if line.strip()]
    return lines[-1] if lines else ""


def test_a_compatible_vc_frame_on_path_is_kept(tmp_path: Path) -> None:
    _vcframe_release(tmp_path)
    own = _executable(tmp_path / "bin/vc-frame", "#!/bin/sh\necho 'vc-frame 4.9.1'\n")

    result = _run_frame_installer(
        tmp_path, REQUIRE_FOUNDATIONS="0", **_trusting(tmp_path, own)
    )
    output = result.stdout + result.stderr

    assert result.returncode == 0, output
    assert f"vc-frame already installed: {own.resolve()}" in output
    assert not _frame_store(tmp_path).exists()
    assert not (tmp_path / "home/.local/bin/vc-frame").exists()


def test_a_vc_frame_asset_that_misses_its_sha256_is_refused(tmp_path: Path) -> None:
    target = _vcframe_release(tmp_path, checksum="0" * 64)

    result = _run_frame_installer(tmp_path)
    output = result.stdout + result.stderr

    # vc-frame is a carrier prerequisite: the refusal is final and its one
    # actionable sentence is the last line on stderr.
    assert result.returncode == 1, output
    last = _last_stderr_line(result)
    assert last.endswith("Resolve this refusal and retry Upgrade."), output
    assert not (tmp_path / "home/.local/bin/vc-frame").exists()
    assert not _frame_store(tmp_path).exists()
    if target == "unpublished-host":
        assert "publishes no release asset" in last
    else:
        assert "does not match its release .sha256" in last


def test_a_matching_vc_frame_asset_still_needs_the_publishers_signature_on_macos(
    tmp_path: Path,
) -> None:
    target = _vcframe_release(tmp_path)

    result = _run_frame_installer(tmp_path, REQUIRE_FOUNDATIONS="0")
    output = result.stdout + result.stderr
    link = tmp_path / "home/.local/bin/vc-frame"

    if target.endswith("apple-darwin"):
        assert (
            "is not io.vetcoders.vc-frame signed by Developer ID team MW223P3NPX"
            in output
        )
        assert not link.exists()
        assert not _frame_store(tmp_path).exists()
    elif target != "unpublished-host":
        # Linux carries no Developer ID; the .sha256 is the publisher check.
        assert link.is_symlink(), output
        installed = link.resolve()
        assert installed.parent.parent == _frame_store(tmp_path).resolve()
        assert installed.parent.name.startswith(_pinned_frame_version() + "-")
        assert f"Installed vc-frame {_pinned_frame_version()}" in output
    else:
        assert "publishes no release asset" in output


def test_an_incompatible_vc_frame_release_is_never_linked(tmp_path: Path) -> None:
    target = _vcframe_release(tmp_path, version="5.0.0")

    result = _run_frame_installer(tmp_path, REQUIRE_FOUNDATIONS="0")
    output = result.stdout + result.stderr

    assert not (tmp_path / "home/.local/bin/vc-frame").exists()
    if target in {"x86_64-unknown-linux-musl", "aarch64-unknown-linux-musl"}:
        assert "is not compatible with this runtime" in output


def test_vc_frame_never_overwrites_another_install_in_the_launcher_bin(
    tmp_path: Path,
) -> None:
    _vcframe_release(tmp_path)
    foreign = _executable(
        tmp_path / "home/.local/bin/vc-frame", "#!/bin/sh\necho 'vc-frame 4.3.3'\n"
    )

    # Trust the foreign file so its version, not its signature, is what refuses.
    result = _run_frame_installer(
        tmp_path,
        path=[tmp_path / "home/.local/bin", tmp_path / "bin"],
        **_trusting(tmp_path, foreign),
    )
    output = result.stdout + result.stderr

    assert result.returncode == 1, output
    assert foreign.read_text(encoding="utf-8") == "#!/bin/sh\necho 'vc-frame 4.3.3'\n"
    assert not foreign.is_symlink()
    assert "belongs to another install; not overwriting it" in output
    assert "incompatible vc-frame" in output


@pytest.mark.skipif(
    platform.system() != "Linux", reason="Darwin assets need the publisher signature"
)
def test_a_managed_vc_frame_link_moves_to_the_pinned_release(tmp_path: Path) -> None:
    _vcframe_release(tmp_path)
    old_store = _frame_store(tmp_path) / "4.5.0-000000000000"
    old = _executable(old_store / "vc-frame", "#!/bin/sh\necho 'vc-frame 4.5.0'\n")
    link = tmp_path / "home/.local/bin/vc-frame"
    link.parent.mkdir(parents=True)
    link.symlink_to(old)

    result = _run_frame_installer(
        tmp_path, path=[link.parent, tmp_path / "bin"], REQUIRE_FOUNDATIONS="0"
    )

    assert link.is_symlink(), result.stdout + result.stderr
    assert link.resolve() != old.resolve()
    assert link.resolve().parent.name.startswith(_pinned_frame_version() + "-")
    # The binary a running server started from is never removed.
    assert old.read_text(encoding="utf-8") == "#!/bin/sh\necho 'vc-frame 4.5.0'\n"


def test_check_mode_names_the_pinned_vc_frame_release(tmp_path: Path) -> None:
    target = _vcframe_release(tmp_path)

    check = _run_installer(
        tmp_path,
        "--check",
        "vc-frame",
        path=[tmp_path / "bin"],
        VCFRAME_RELEASE_BASE=f"file://{tmp_path / 'frame-release'}",
    )
    output = check.stdout + check.stderr

    assert check.returncode == 0, output
    assert not (tmp_path / "home/.local/bin/vc-frame").exists()
    if target != "unpublished-host":
        assert (
            f"Would install vc-frame {_pinned_frame_version()} from "
            f"file://{tmp_path / 'frame-release'}/vc-frame-{target}.tar.gz" in output
        )


def _pinned_frame_source(
    tmp_path: Path, version: str, *trusted: Path
) -> dict[str, str]:
    env = _trusting(tmp_path, *trusted)
    components_path = Path(env["VIBECRAFTED_SOURCE"]) / "config/source-components.json"
    data = json.loads(components_path.read_text(encoding="utf-8"))
    data["components"]["vc-frame"]["version"] = version
    components_path.write_text(json.dumps(data), encoding="utf-8")
    return env


def test_an_older_compatible_vc_frame_upgrades_to_pinned_release(
    tmp_path: Path,
) -> None:
    target = _vcframe_release(tmp_path, version="4.7.0")
    if target == "unpublished-host":
        pytest.skip("unpublished host target")
    store = _frame_store(tmp_path)
    old_contents = "#!/bin/sh\necho 'vc-frame 4.6.2+g0ad5e74e'\n"
    old_digest = hashlib.sha256(old_contents.encode()).hexdigest()[:12]
    old_store = store / f"4.6.2-{old_digest}"
    old = _executable(old_store / "vc-frame", old_contents)
    idle_contents = "#!/bin/sh\necho 'vc-frame 4.6.1'\n"
    idle_digest = hashlib.sha256(idle_contents.encode()).hexdigest()[:12]
    idle = _executable(store / f"4.6.1-{idle_digest}/vc-frame", idle_contents)
    foreign = _executable(store / "4.6.0-000000000000/vc-frame")
    alias = store / "4.5.0-111111111111"
    alias.symlink_to(foreign.parent, target_is_directory=True)
    link = tmp_path / "home/.local/bin/vc-frame"
    link.parent.mkdir(parents=True)
    link.symlink_to(old)

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir(exist_ok=True)
    _executable(
        fake_bin / "lsof",
        '#!/bin/sh\ncase "$4" in\n'
        "  */4.6.2-*/vc-frame) echo 1234; exit 0 ;;\n"
        "  *) exit 1 ;;\nesac\n",
    )
    if platform.system() == "Darwin":
        _executable(
            fake_bin / "codesign",
            "#!/bin/sh\n"
            'if [ "$1" = "-dv" ]; then\n'
            '  printf "Identifier=io.vetcoders.vc-frame\\nTeamIdentifier=MW223P3NPX\\n" >&2\n'
            "fi\n"
            "exit 0\n",
        )
    env = _pinned_frame_source(tmp_path, "4.7.0", old)
    # Trust the extracted candidate in external_products.py without touching repo files.
    products_copy = (
        Path(env["VIBECRAFTED_SOURCE"])
        / "vibecrafted-core/vibecrafted_core/external_products.py"
    )
    products_copy.write_text(
        products_copy.read_text(encoding="utf-8").replace(
            "def _require_developer_id(path, identifier):",
            "def _require_developer_id(path, identifier):\n    return None\n"
            "def _unused_require_developer_id(path, identifier):",
        ),
        encoding="utf-8",
    )

    result = _run_frame_installer(tmp_path, path=[link.parent, fake_bin], **env)
    output = result.stdout + result.stderr

    assert result.returncode == 0, output
    assert (
        "vc-frame 4.6.2 at" in output and "older than pinned 4.7.0; upgrading" in output
    )
    assert link.is_symlink()
    assert link.resolve().parent.name.startswith("4.7.0-")
    assert "Installed vc-frame 4.7.0" in output
    assert old.read_text(encoding="utf-8") == old_contents
    assert not idle.parent.exists()
    assert alias.is_symlink() and foreign.is_file()

    # Second run when already at 4.7.0 skips re-download completely.
    rerun = _run_installer(
        tmp_path,
        "vc-frame",
        path=[link.parent, fake_bin],
        VCFRAME_RELEASE_BASE=f"file://{tmp_path / 'no-release-fetch'}",
        **env,
    )
    assert rerun.returncode == 0, rerun.stdout + rerun.stderr
    assert "vc-frame already installed:" in rerun.stdout + rerun.stderr


@pytest.mark.skipif(
    platform.system() != "Darwin", reason="Darwin Developer ID signature check"
)
def test_upgrade_refuses_unsigned_vc_frame_and_preserves_older_installed(
    tmp_path: Path,
) -> None:
    _vcframe_release(tmp_path, version="4.7.0")
    old_store = _frame_store(tmp_path) / "4.6.2-000000000000"
    old = _executable(
        old_store / "vc-frame", "#!/bin/sh\necho 'vc-frame 4.6.2+g0ad5e74e'\n"
    )
    link = tmp_path / "home/.local/bin/vc-frame"
    link.parent.mkdir(parents=True)
    link.symlink_to(old)
    env = _pinned_frame_source(tmp_path, "4.7.0", old)

    result = _run_frame_installer(tmp_path, path=[link.parent, tmp_path / "bin"], **env)
    output = result.stdout + result.stderr

    assert result.returncode == 1, output
    assert (
        "is not io.vetcoders.vc-frame signed by Developer ID team MW223P3NPX" in output
    )
    assert link.resolve() == old.resolve()


def test_check_mode_reports_upgrade_when_installed_vc_frame_is_older_than_pin(
    tmp_path: Path,
) -> None:
    target = _vcframe_release(tmp_path, version="4.7.0")
    if target == "unpublished-host":
        pytest.skip("unpublished host target")
    old_store = _frame_store(tmp_path) / "4.6.2-000000000000"
    old = _executable(
        old_store / "vc-frame", "#!/bin/sh\necho 'vc-frame 4.6.2+g0ad5e74e'\n"
    )
    link = tmp_path / "home/.local/bin/vc-frame"
    link.parent.mkdir(parents=True)
    link.symlink_to(old)
    env = _pinned_frame_source(tmp_path, "4.7.0", old)

    check = _run_installer(
        tmp_path,
        "--check",
        "vc-frame",
        path=[link.parent, tmp_path / "bin"],
        VCFRAME_RELEASE_BASE=f"file://{tmp_path / 'frame-release'}",
        **env,
    )
    output = check.stdout + check.stderr

    assert check.returncode == 0, output
    assert (
        f"Would upgrade vc-frame 4.6.2 -> 4.7.0 from "
        f"file://{tmp_path / 'frame-release'}/vc-frame-{target}.tar.gz" in output
    )
    assert link.resolve() == old.resolve()


# --- vc-terminal from its own GitHub release (macOS) ----------------------------

TERMINAL_ASSET = "vc-terminal-aarch64-apple-darwin.zip"


def _terminal_state() -> str:
    """How this host's fixed /Applications/vc-terminal.app answers the resolver.

    The terminal path is a fixed admission constant with no test override, so
    the installer's branch depends on the machine running the test.
    """
    if platform.system() != "Darwin":
        return "not-macos"
    if platform.machine() != "arm64":
        return "unpublished-host"
    resolved = subprocess.run(
        [
            sys.executable,
            "-I",
            str(REPO_ROOT / "vibecrafted-core/vibecrafted_core/external_products.py"),
            "terminal",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if resolved.returncode == 0:
        return "admitted"
    return "occupied" if Path("/Applications/vc-terminal.app").exists() else "absent"


def _vcterminal_release(tmp_path: Path, *, checksum: str | None = None) -> None:
    """A file:// release directory with an unsigned app in the installer's ZIP."""
    release = tmp_path / "terminal-release"
    release.mkdir()
    asset = release / TERMINAL_ASSET
    info = plistlib.dumps(
        {
            "CFBundleIdentifier": "io.vetcoders.vc-terminal",
            "CFBundleShortVersionString": _pinned_version("vc-terminal"),
        }
    )
    with zipfile.ZipFile(asset, "w") as archive:
        archive.writestr("vc-terminal.app/Contents/Info.plist", info)
        archive.writestr(
            "vc-terminal.app/Contents/MacOS/vc-terminal", "#!/bin/sh\nexit 0\n"
        )
    digest = checksum or hashlib.sha256(asset.read_bytes()).hexdigest()
    (release / f"{TERMINAL_ASSET}.sha256").write_text(
        f"{digest}  {TERMINAL_ASSET}\n", encoding="utf-8"
    )


def _run_terminal_installer(
    tmp_path: Path, *args: str, **extra: str
) -> subprocess.CompletedProcess[str]:
    return _run_installer(
        tmp_path,
        *args,
        "vc-terminal",
        path=[tmp_path / "bin"],
        VCTERMINAL_RELEASE_BASE=f"file://{tmp_path / 'terminal-release'}",
        **extra,
    )


def _assert_terminal_branch(
    result: subprocess.CompletedProcess[str], state: str, absent_message: str
) -> None:
    output = result.stdout + result.stderr
    if state == "not-macos":
        # A real run refuses the explicit target off macOS (5a8dfa61); install.sh
        # names vc-terminal on macOS only, and --check reports "nothing to install".
        assert result.returncode == 1, output
        assert "vc-terminal requires macOS; omit this target on linux" in output
        assert _last_stderr_line(result).endswith(
            "Resolve this refusal and retry Upgrade."
        ), output
    elif state == "admitted":
        assert "vc-terminal already installed" in output
    elif state == "unpublished-host":
        assert "vc-terminal publishes no build for macOS/" in output
    elif state == "occupied":
        # An existing unadmitted app belongs to the user: preserved, never replaced.
        assert result.returncode == 1, output
        assert "is not admitted and was preserved" in output
        assert _last_stderr_line(result).endswith("retry Upgrade."), output
    else:
        assert result.returncode == 1, output
        assert absent_message in output
        assert _last_stderr_line(result).endswith(
            "Resolve this refusal and retry Upgrade."
        ), output
        assert not Path("/Applications/vc-terminal.app").exists()


def test_a_vc_terminal_asset_that_misses_its_sha256_is_refused(tmp_path: Path) -> None:
    _vcterminal_release(tmp_path, checksum="0" * 64)

    result = _run_terminal_installer(tmp_path)

    _assert_terminal_branch(
        result, _terminal_state(), "does not match its release .sha256"
    )


def test_a_matching_vc_terminal_asset_still_needs_the_publishers_signature(
    tmp_path: Path,
) -> None:
    _vcterminal_release(tmp_path)

    result = _run_terminal_installer(tmp_path)

    _assert_terminal_branch(
        result,
        _terminal_state(),
        "is not io.vetcoders.vc-terminal signed by Developer ID team MW223P3NPX",
    )


def test_a_linux_runtime_launcher_is_that_runtimes_own_frame(tmp_path: Path) -> None:
    """Install (Linux Matrix), 2026-11-20 on: every fresh Linux install refused.

    A Linux Runtime Pack carries the vc-frame engine (libexec) and publishes its
    product-entry launcher in the launcher bin before foundations run. The
    resolver skips runtime launchers by design, so vc-frame provisioning (the
    default run since 09649c28, install.sh's explicit target since 5a8dfa61)
    met the runtime's own frame as "another install". Off macOS that launcher
    is the frame; on macOS the runtime publishes none, and the refusal stays.
    """
    _vcframe_release(tmp_path)
    body = (
        "#!/bin/bash\n"
        f"export VIBECRAFTED_RUNTIME_ROOT={tmp_path / 'runtime/generation'}\n"
        'exec "$VIBECRAFTED_RUNTIME_ROOT/bin/vc-frame" "$@"\n'
    )
    launcher = _executable(tmp_path / "home/.local/bin/vc-frame", body)

    for system, machine in (("Linux", "x86_64"), ("Darwin", "arm64")):
        fake = tmp_path / f"uname-{system}"
        _executable(
            fake / "uname",
            f'#!/bin/sh\ncase "$1" in -s) echo {system} ;; -m) echo {machine} ;;'
            ' *) /usr/bin/uname "$@" ;; esac\n',
        )
        result = _run_frame_installer(
            tmp_path, path=[fake, tmp_path / "home/.local/bin", tmp_path / "bin"]
        )
        output = result.stdout + result.stderr
        if system == "Linux":
            assert result.returncode == 0, output
            assert "vc-frame is carried by the Runtime Pack" in output
            assert "belongs to another install" not in output
        else:
            assert result.returncode == 1, output
            assert "belongs to another install; not overwriting it" in output
        assert launcher.read_text(encoding="utf-8") == body
        assert not _frame_store(tmp_path).exists()


def test_the_default_macos_run_includes_vc_terminal(tmp_path: Path) -> None:
    _vcterminal_release(tmp_path)

    result = _run_installer(
        tmp_path,
        "--check",
        path=[tmp_path / "bin"],
        VCTERMINAL_RELEASE_BASE=f"file://{tmp_path / 'terminal-release'}",
    )
    output = result.stdout + result.stderr
    state = _terminal_state()

    assert not Path(str(tmp_path / "home/Applications")).exists()
    if state == "not-macos":
        assert "vc-terminal" not in output
    elif state == "absent":
        assert (
            f"Would install vc-terminal {_pinned_version('vc-terminal')} from "
            f"file://{tmp_path / 'terminal-release'}/{TERMINAL_ASSET}" in output
        )
    elif state == "admitted":
        assert "vc-terminal already installed" in output


# --- screenscribe from PyPI through pipx ---------------------------------------


def test_screenscribe_uses_uv_with_compatible_python_and_external_bin(
    tmp_path: Path,
    channel_env: dict[str, str],
) -> None:
    fake_bin = tmp_path / "bin"
    capture = tmp_path / "uv-args.txt"
    screenscribe = tmp_path / "provider-bin/screenscribe"
    screenscribe.parent.mkdir()
    _executable(fake_bin / "pipx", "#!/bin/sh\nexit 3\n")
    _executable(
        fake_bin / "uv",
        "#!/bin/sh\nset -eu\n"
        'if [ "$1 $2" = "tool dir" ]; then\n'
        '  dirname "$SCREENSCRIBE_BIN"\n'
        'elif [ "$1 $2" = "tool install" ]; then\n'
        '  test "${UV_NO_CONFIG-}" = 1 || exit 13\n'
        '  test "${PIP_CONFIG_FILE-}" = /dev/null || exit 14\n'
        '  test "${PIP_INDEX_URL-}" = https://pypi.org/simple || exit 15\n'
        '  test -z "${UV_INDEX-}${UV_EXTRA_INDEX_URL-}${UV_FIND_LINKS-}${PIP_EXTRA_INDEX_URL-}${PIP_FIND_LINKS-}" || exit 16\n'
        '  printf "%s\\n" "$@" > "$UV_CAPTURE"\n'
        '  printf "#!/bin/sh\\nexit 0\\n" > "$SCREENSCRIBE_BIN"\n'
        '  chmod +x "$SCREENSCRIBE_BIN"\n'
        "else\n  exit 2\nfi\n",
    )
    result = _run_installer(
        tmp_path,
        "screenscribe",
        path=[fake_bin],
        REQUIRE_FOUNDATIONS="1",
        UV_CAPTURE=str(capture),
        SCREENSCRIBE_BIN=str(screenscribe),
        **channel_env,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    args = capture.read_text().splitlines()
    assert args[:2] == ["tool", "install"]
    assert args[args.index("--python") + 1] == ">=3.11"
    assert args[args.index("--default-index") + 1] == "https://pypi.org/simple"
    assert "--no-config" in args
    assert args[-1] == "screenscribe"
    assert screenscribe.exists()


def test_screenscribe_installs_from_pypi_through_pipx(
    tmp_path: Path, channel_env: dict[str, str]
) -> None:
    fake_bin = tmp_path / "bin"
    capture = tmp_path / "pipx-args.txt"
    screenscribe = fake_bin / "screenscribe"
    _executable(
        fake_bin / "pipx",
        "#!/bin/sh\n"
        "set -eu\n"
        '  test "${UV_NO_CONFIG-}" = 1 || exit 13\n'
        '  test "${PIP_CONFIG_FILE-}" = /dev/null || exit 14\n'
        '  test "${PIP_INDEX_URL-}" = https://pypi.org/simple || exit 15\n'
        '  test -z "${UV_INDEX-}${UV_EXTRA_INDEX_URL-}${UV_FIND_LINKS-}${PIP_EXTRA_INDEX_URL-}${PIP_FIND_LINKS-}" || exit 16\n'
        'printf "%s\\n" "$@" > "$PIPX_CAPTURE"\n'
        "printf '#!/bin/sh\\nexit 0\\n' > \"$SCREENSCRIBE_BIN\"\n"
        'chmod +x "$SCREENSCRIBE_BIN"\n',
    )

    result = _run_installer(
        tmp_path,
        "screenscribe",
        path=[fake_bin],
        PIPX_CAPTURE=str(capture),
        REQUIRE_FOUNDATIONS="1",
        SCREENSCRIBE_BIN=str(screenscribe),
        **channel_env,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert capture.read_text(encoding="utf-8").splitlines() == [
        "install",
        "--force",
        "--index-url",
        "https://pypi.org/simple",
        "screenscribe",
    ]


def _uv_release(tmp_path: Path, *, checksum: str | None = None) -> Path:
    """A file:// directory shaped like astral-sh/uv release assets for this host."""
    target = {
        ("Darwin", "arm64"): "aarch64-apple-darwin",
        ("Darwin", "x86_64"): "x86_64-apple-darwin",
        ("Linux", "x86_64"): "x86_64-unknown-linux-gnu",
        ("Linux", "aarch64"): "aarch64-unknown-linux-gnu",
    }[(platform.system(), platform.machine())]
    staged = tmp_path / "uv-staged" / f"uv-{target}"
    _executable(
        staged / "uv",
        "#!/bin/sh\nset -eu\n"
        'if [ "$1 $2" = "tool dir" ]; then\n'
        '  dirname "$SCREENSCRIBE_BIN"\n'
        'elif [ "$1 $2" = "tool install" ]; then\n'
        '  printf "#!/bin/sh\\nexit 0\\n" > "$SCREENSCRIBE_BIN"\n'
        '  chmod +x "$SCREENSCRIBE_BIN"\n'
        "else\n  exit 2\nfi\n",
    )
    release = tmp_path / "uv-release"
    release.mkdir()
    asset = release / f"uv-{target}.tar.gz"
    with tarfile.open(asset, "w:gz") as archive:
        archive.add(staged, arcname=staged.name)
    digest = checksum or hashlib.sha256(asset.read_bytes()).hexdigest()
    (release / f"{asset.name}.sha256").write_text(f"{digest}  {asset.name}\n")
    return release


def test_a_clean_host_fetches_uv_to_install_screenscribe(tmp_path: Path) -> None:
    # A clean Mac (2026-10-22): no brew, uv or pipx, system python3 3.9.
    # `pip install --user pipx` landed outside PATH and 3.9 cannot run
    # ScreenScribe, so the public install exited 1 with a working runtime.
    release = _uv_release(tmp_path)
    screenscribe = tmp_path / "provider-bin/screenscribe"
    screenscribe.parent.mkdir()

    result = _run_installer(
        tmp_path,
        "screenscribe",
        path=[tmp_path / "bin"],
        REQUIRE_FOUNDATIONS="1",
        SCREENSCRIBE_BIN=str(screenscribe),
        UV_RELEASE_BASE=f"file://{release}",
    )
    output = result.stdout + result.stderr

    assert result.returncode == 0, output
    assert list((tmp_path / "home").rglob("tools/uv/bin/uv")), output
    assert "Installing screenscribe from PyPI via uv" in output
    assert screenscribe.exists()


def test_a_uv_download_that_misses_its_sha256_is_refused(tmp_path: Path) -> None:
    release = _uv_release(tmp_path, checksum="0" * 64)

    result = _run_installer(
        tmp_path,
        "screenscribe",
        path=[tmp_path / "bin"],
        REQUIRE_FOUNDATIONS="1",
        UV_RELEASE_BASE=f"file://{release}",
    )
    output = result.stdout + result.stderr

    assert result.returncode != 0, output
    assert "does not match its sha256" in output
    assert not list((tmp_path / "home").rglob("tools/uv/bin/uv"))


@pytest.mark.parametrize("required", ["0", "1"])
def test_uv_channel_failure_keeps_foundation_admission_explicit(
    tmp_path: Path, required: str
) -> None:
    fake_bin = tmp_path / "bin"
    _executable(fake_bin / "uv", "#!/bin/sh\nexit 1\n")
    result = _run_installer(
        tmp_path, "screenscribe", path=[fake_bin], REQUIRE_FOUNDATIONS=required
    )
    assert (result.returncode == 0) == (required == "0")
    # Diagnostics belong on stderr; stdout stays free for machine readers.
    assert "uv failed to install screenscribe from PyPI." in result.stderr


def test_the_default_run_refuses_a_missing_foundation(tmp_path: Path) -> None:
    # Vetcoders decision (2026-10-06): the public channels (npm, GitHub
    # releases, PyPI) exist precisely so a missing foundation can hard-fail —
    # an install that "succeeds" without the product spine is the stale-
    # vendored-copy failure mode the channels were built to kill. No
    # REQUIRE_FOUNDATIONS in the environment: the default decides.
    fake_bin = tmp_path / "bin"
    _executable(fake_bin / "uv", "#!/bin/sh\nexit 1\n")
    result = _run_installer(tmp_path, "screenscribe", path=[fake_bin])
    output = result.stdout + result.stderr
    assert result.returncode != 0, output
    assert "uv failed to install screenscribe from PyPI." in output


def _run_screenscribe_install_with_failing_pipx(
    tmp_path: Path, *, require_foundations: str
) -> subprocess.CompletedProcess[str]:
    # Ubuntu 22.04 CI, 2026-09-24: pipx's default interpreter is 3.10 while
    # screenscribe requires >=3.11, so pipx exits non-zero.
    fake_bin = tmp_path / "bin"
    _executable(fake_bin / "pipx", "#!/bin/sh\nexit 1\n")
    return _run_installer(
        tmp_path,
        "screenscribe",
        path=[fake_bin],
        REQUIRE_FOUNDATIONS=require_foundations,
    )


def test_a_screenscribe_install_failure_is_named_but_does_not_abort_make_install(
    tmp_path: Path,
) -> None:
    result = _run_screenscribe_install_with_failing_pipx(
        tmp_path, require_foundations="0"
    )
    output = result.stdout + result.stderr

    assert result.returncode == 0, output
    assert "pipx failed to install screenscribe." in output
    assert "Python >= 3.11" in output
    assert "screenscribe unavailable" in output


def test_strict_foundations_still_refuse_a_missing_screenscribe(
    tmp_path: Path,
) -> None:
    result = _run_screenscribe_install_with_failing_pipx(
        tmp_path, require_foundations="1"
    )

    assert result.returncode != 0, result.stdout + result.stderr


@pytest.mark.parametrize("foundation", ["loctree", "aicx"])
def test_required_failure_remains_named_after_later_agent_success(
    tmp_path: Path, foundation: str
) -> None:
    fake_bin = tmp_path / "bin"
    for binary in ("node", "claude", "codex", "junie", "grok", "agy", "cursor-agent"):
        _executable(fake_bin / binary)
    # A failed foundation channel precedes a successful optional phase. The
    # caller retains only the final stdout lines and final stderr lines.
    _executable(fake_bin / "npm", "#!/bin/sh\necho 'channel unavailable'\nexit 1\n")
    result = _run_installer(
        tmp_path,
        foundation,
        "agents",
        path=[fake_bin],
        REQUIRE_FOUNDATIONS="1",
    )
    assert result.returncode != 0, result.stdout + result.stderr
    assert "All agent CLIs installed" in result.stdout
    retained = "\n".join(result.stderr.splitlines()[-6:])
    assert foundation in retained, (
        "A failed required foundation must remain identifiable after a later "
        f"successful phase; final diagnostic was {retained!r}"
    )


def test_runtime_install_retains_early_failure_evidence(tmp_path: Path) -> None:
    generation = tmp_path / "payload"
    marker = "required-foundation-root-cause-before-later-success"
    _executable(
        generation / "scripts/install-foundations.sh",
        "#!/bin/sh\n"
        f"echo '{marker}'\n"
        "i=0; while [ $i -lt 40 ]; do echo 'later successful optional phase'; "
        "i=$((i+1)); done\nexit 1\n",
    )
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import json, sys; from pathlib import Path; "
                "from scripts.vetcoders_install import _ensure_foundations_installed; "
                "print(json.dumps(_ensure_foundations_installed(Path(sys.argv[1]), skip=False)))"
            ),
            str(generation),
        ],
        cwd=REPO_ROOT,
        env={
            **os.environ,
            "HOME": str(tmp_path / "home"),
            "VIBECRAFTED_HOME": str(tmp_path / "state"),
            "VIBECRAFTED_RUNTIME_HOME": str(tmp_path / "runtime"),
            "TMPDIR": str(tmp_path),
        },
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    receipt = json.loads(result.stdout.splitlines()[-1])
    assert receipt["status"] == "failed"
    assert receipt["exit_code"] == 1
    evidence = result.stdout + result.stderr
    diagnostic_log = receipt.get("diagnostic_log")
    if diagnostic_log:
        log = Path(diagnostic_log).resolve()
        assert log.is_relative_to(tmp_path.resolve())
        assert not log.is_relative_to(generation.resolve())
        evidence += log.read_text()
    assert marker in evidence, "The caller discarded the actual early failure evidence"


@pytest.mark.parametrize(
    "missing",
    [None, "config.kdl", "vc-composer.sh", "layouts/operator.kdl", "Launchpad"],
)
def test_canonical_frame_config_passes_strict_cockpit_gate(
    tmp_path: Path, missing: str | None
) -> None:
    """The shipped Frame-owned layout contract must pass the cockpit inspection.

    Real provisioning ends at resolver admission, before the runtime publishes
    its configuration; the cockpit inspection is the ``--check`` report.
    """
    source = REPO_ROOT / "vibecrafted-core/vibecrafted_core/config/vc-frame"
    config = tmp_path / "home/.config/vibecrafted/vc-frame"
    for name in ("config.kdl", "vc-composer.sh", "layouts/operator.kdl"):
        target = config / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes((source / name).read_bytes())
        if name.endswith(".sh"):
            target.chmod(0o755)
    if missing == "Launchpad":
        layout = config / "layouts/operator.kdl"
        layout.write_text(layout.read_text().replace("Launchpad", "Start here"))
    elif missing:
        (config / missing).unlink()
    fake_bin = tmp_path / "bin"
    frame = _executable(
        fake_bin / "vc-frame", f"#!/bin/sh\necho 'vc-frame {_pinned_frame_version()}'\n"
    )
    _executable(fake_bin / "vc-start")

    result = _run_installer(
        tmp_path,
        "--check",
        "vc-frame",
        path=[fake_bin],
        REQUIRE_FOUNDATIONS="1",
        **_trusting(tmp_path, frame),
    )
    output = result.stdout + result.stderr

    assert result.returncode == 0, output
    assert f"vc-frame already installed: {frame.resolve()}" in output
    if missing:
        assert "cockpit: NOT READY" in result.stderr, output
        assert "cockpit: READY" not in result.stdout
    else:
        assert "cockpit: READY" in result.stdout, output
        assert "cockpit: Launchpad layout" in result.stdout
