"""Contract tests for opt-in GhosttyKit linking and bundled runtime resources."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SHELL_AGENT = REPO_ROOT / "vibecrafted-app/shell-agent"
GENERATE_XCODE = SHELL_AGENT / "scripts/generate-xcode.sh"
PROJECT_YML = SHELL_AGENT / "app/project.yml"
THEMES_DIR = SHELL_AGENT / "app/Vibecrafted/CommandDeck/Themes"
MAKEFILE = SHELL_AGENT / "Makefile"
RELEASE_SCRIPT = REPO_ROOT / "scripts/build-vibecrafted-release.sh"
GHOSTTY_SWIFT = SHELL_AGENT / "app/Vibecrafted/CommandDeck/NativeFrameGhostty.swift"


def _make_synthetic_checkout(
    tmp_path: Path, *, with_donor: bool = True, with_resources: bool = False
) -> tuple[Path, Path, Path]:
    checkout = tmp_path / "vibecrafted"
    scripts_dir = checkout / "vibecrafted-app/shell-agent/scripts"
    app_dir = checkout / "vibecrafted-app/shell-agent/app"
    scripts_dir.mkdir(parents=True)
    app_dir.mkdir(parents=True)

    script = scripts_dir / "generate-xcode.sh"
    shutil.copy2(GENERATE_XCODE, script)
    script.chmod(0o755)
    shutil.copy2(PROJECT_YML, app_dir / "project.yml")
    shutil.copytree(THEMES_DIR, app_dir / "Vibecrafted/CommandDeck/Themes")

    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    record_file = tmp_path / "xcodegen-spec.yml"
    args_file = tmp_path / "xcodegen-args.txt"
    xcodegen = fake_bin / "xcodegen"
    xcodegen.write_text(
        f"""#!/usr/bin/env python3
import pathlib, shutil, sys
args = sys.argv[1:]
pathlib.Path({str(args_file)!r}).write_text("\\n".join(args), encoding="utf-8")
if "--spec" in args:
    spec = pathlib.Path(args[args.index("--spec") + 1])
else:
    spec = pathlib.Path("project.yml")
shutil.copy2(spec, {str(record_file)!r})
""",
        encoding="utf-8",
    )
    xcodegen.chmod(0o755)

    donor_dir = tmp_path / "vc_/macos/GhosttyKit.xcframework"
    if with_donor:
        donor_dir.mkdir(parents=True)
    if with_resources:
        share = tmp_path / "vc_/zig-out/share"
        terminfo_entry = share / "terminfo/78/xterm-ghostty"
        terminfo_entry.parent.mkdir(parents=True)
        terminfo_entry.write_text("xterm-ghostty\n", encoding="utf-8")
        shell_int = share / "ghostty/shell-integration/zsh"
        shell_int.mkdir(parents=True)
        (shell_int / ".zshenv").write_text("# stub\n", encoding="utf-8")

    return script, fake_bin, record_file


def _base_env(fake_bin: Path) -> dict[str, str]:
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("VC_")
        or key
        not in {
            "VC_ENABLE_GHOSTTY_KIT",
            "VC_REQUIRE_GHOSTTY_KIT",
            "VC_DISABLE_GHOSTTY_KIT",
            "VC_GHOSTTY_KIT_XCFRAMEWORK",
        }
    }
    env["PATH"] = f"{fake_bin}:{env.get('PATH', '/usr/bin:/bin')}"
    return env


def test_generate_xcode_defaults_to_non_ghostty_even_with_sibling_donor(
    tmp_path: Path,
) -> None:
    script, fake_bin, record_file = _make_synthetic_checkout(tmp_path, with_donor=True)

    result = subprocess.run(
        [str(script)],
        env=_base_env(fake_bin),
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert "GhosttyKit opt-in not enabled" in result.stdout
    spec = record_file.read_text(encoding="utf-8")
    assert "GhosttyKit.xcframework" not in spec
    assert '"Metal"' not in spec


def test_generate_xcode_links_ghostty_only_when_explicitly_enabled(
    tmp_path: Path,
) -> None:
    script, fake_bin, record_file = _make_synthetic_checkout(tmp_path, with_donor=True)
    env = _base_env(fake_bin)
    env["VC_ENABLE_GHOSTTY_KIT"] = "1"

    result = subprocess.run(
        [str(script)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert "linking native Metal GhosttyKit.xcframework" in result.stdout
    spec = record_file.read_text(encoding="utf-8")
    assert "GhosttyKit.xcframework" in spec
    assert '"Metal"' in spec
    assert '"-lc++"' in spec


def test_disable_flag_overrides_enable_flag(tmp_path: Path) -> None:
    script, fake_bin, record_file = _make_synthetic_checkout(tmp_path, with_donor=True)
    env = _base_env(fake_bin)
    env["VC_ENABLE_GHOSTTY_KIT"] = "1"
    env["VC_DISABLE_GHOSTTY_KIT"] = "1"

    result = subprocess.run(
        [str(script)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert "GhosttyKit disabled" in result.stdout
    spec = record_file.read_text(encoding="utf-8")
    assert "GhosttyKit.xcframework" not in spec


def test_disable_and_require_flags_fail_closed(tmp_path: Path) -> None:
    script, fake_bin, _ = _make_synthetic_checkout(tmp_path, with_donor=True)
    env = _base_env(fake_bin)
    env["VC_DISABLE_GHOSTTY_KIT"] = "1"
    env["VC_REQUIRE_GHOSTTY_KIT"] = "1"

    result = subprocess.run(
        [str(script)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode != 0
    assert "Conflicting flags" in result.stderr


@pytest.mark.parametrize("with_donor", [False, True])
def test_require_flag_enforces_ghostty_presence(
    tmp_path: Path, with_donor: bool
) -> None:
    script, fake_bin, record_file = _make_synthetic_checkout(
        tmp_path, with_donor=with_donor
    )
    env = _base_env(fake_bin)
    env["VC_REQUIRE_GHOSTTY_KIT"] = "1"

    result = subprocess.run(
        [str(script)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    if with_donor:
        assert result.returncode == 0, result.stderr
        assert "GhosttyKit.xcframework" in record_file.read_text(encoding="utf-8")
    else:
        assert result.returncode != 0
        assert "Nightly requires GhosttyKit.xcframework" in result.stderr


@pytest.mark.parametrize(
    "missing", ["ghostty", "terminfo", "terminfo/78/xterm-ghostty"]
)
def test_required_resources_fail_closed(tmp_path: Path, missing: str) -> None:
    script, fake_bin, _ = _make_synthetic_checkout(tmp_path, with_resources=True)
    resource = tmp_path / "vc_/zig-out/share" / missing
    resource.rename(tmp_path / "omitted")
    dest = tmp_path / "resources"
    env = _base_env(fake_bin)
    env["VC_REQUIRE_GHOSTTY_KIT"] = "1"
    result = subprocess.run(
        [str(script), "--resources", str(dest)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 1
    assert "ERROR:" in result.stderr and f"/share/{missing}" in result.stderr
    assert not dest.exists()


@pytest.mark.parametrize("flag", ["VC_ENABLE_GHOSTTY_KIT", "VC_REQUIRE_GHOSTTY_KIT"])
def test_required_theme_directory_fail_closed(tmp_path: Path, flag: str) -> None:
    script, fake_bin, _ = _make_synthetic_checkout(
        tmp_path, with_donor=True, with_resources=True
    )
    ditto = fake_bin / "ditto"
    ditto.write_text(
        """#!/usr/bin/env python3
import pathlib, shutil, sys
src, dst = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2])
dst.parent.mkdir(parents=True, exist_ok=True)
shutil.copytree(src, dst, dirs_exist_ok=True)
""",
        encoding="utf-8",
    )
    ditto.chmod(0o755)
    themes = (
        tmp_path
        / "vibecrafted/vibecrafted-app/shell-agent/app/Vibecrafted/CommandDeck/Themes"
    )
    shutil.rmtree(themes)
    dest = tmp_path / "resources"
    env = _base_env(fake_bin)
    env[flag] = "1"
    result = subprocess.run(
        [str(script), "--resources", str(dest)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 1
    assert "ERROR:" in result.stderr and "CommandDeck/Themes" in result.stderr
    assert not dest.exists()


@pytest.mark.parametrize("flag", ["VC_ENABLE_GHOSTTY_KIT", "VC_REQUIRE_GHOSTTY_KIT"])
def test_resources_flag_respects_opt_in_and_copies_when_enabled(
    tmp_path: Path,
    flag: str,
) -> None:
    script, fake_bin, _ = _make_synthetic_checkout(
        tmp_path, with_donor=True, with_resources=True
    )
    ditto = fake_bin / "ditto"
    ditto.write_text(
        """#!/usr/bin/env python3
import pathlib, shutil, sys
src, dst = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2])
dst.parent.mkdir(parents=True, exist_ok=True)
shutil.copytree(src, dst, dirs_exist_ok=True)
""",
        encoding="utf-8",
    )
    ditto.chmod(0o755)

    skipped_dest = tmp_path / "skipped-resources"
    skipped = subprocess.run(
        [str(script), "--resources", str(skipped_dest)],
        env=_base_env(fake_bin),
        capture_output=True,
        text=True,
        check=False,
    )
    assert skipped.returncode == 0, skipped.stderr
    assert not skipped_dest.exists()

    enabled_dest = tmp_path / "enabled-resources"
    env = _base_env(fake_bin)
    env[flag] = "1"
    enabled = subprocess.run(
        [str(script), "--resources", str(enabled_dest)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert enabled.returncode == 0, enabled.stderr
    assert (enabled_dest / "terminfo/78/xterm-ghostty").is_file()
    assert (enabled_dest / "ghostty/shell-integration/zsh/.zshenv").is_file()
    assert (enabled_dest / "ghostty/themes/vibecrafted-dark").is_file()
    assert (enabled_dest / "ghostty/themes/vibecrafted-light").is_file()


def test_makefile_and_release_script_isolate_stable_from_ghostty() -> None:
    makefile = MAKEFILE.read_text(encoding="utf-8")
    xcode_block = makefile.split("xcode:\n", 1)[1].split("\n\n", 1)[0]
    assert "VC_ENABLE_GHOSTTY_KIT" not in xcode_block
    assert "VC_REQUIRE_GHOSTTY_KIT" not in xcode_block

    nightly_block = makefile.split("nightly: bindings\n", 1)[1].split("\n\n", 1)[0]
    assert (
        nightly_block.count(
            "VC_ENABLE_GHOSTTY_KIT=1 VC_REQUIRE_GHOSTTY_KIT=1 ./scripts/generate-xcode.sh"
        )
        == 2
    )

    before_signing = nightly_block.split("generate-xcode.sh --resources", 1)[1].split(
        "@codesign", 1
    )[0]
    assert '@test -d "$(NIGHTLY_APP)/Contents/Resources/ghostty" ||' in before_signing
    assert (
        '@test -f "$(NIGHTLY_APP)/Contents/Resources/terminfo/78/xterm-ghostty" ||'
        in before_signing
    )
    assert before_signing.count("exit 1") == 2

    release_script = RELEASE_SCRIPT.read_text(encoding="utf-8")
    assert (
        'VC_DISABLE_GHOSTTY_KIT=1 make -C "$SOURCE_ROOT/vibecrafted-app/shell-agent" bindings xcode'
        in release_script
    )


def test_ghostty_runtime_exports_bundled_resources_and_cleans_up_deinit() -> None:
    source = GHOSTTY_SWIFT.read_text(encoding="utf-8")
    assert '("GHOSTTY_RESOURCES_DIR", "ghostty")' in source
    assert '("TERMINFO", "terminfo")' in source
    assert "setenv(envKey, cPath, 0)" in source

    ensure_ready = source.split("func ensureReady() -> ghostty_app_t? {", 1)[1].split(
        "guard let cfg = ghostty_config_new()", 1
    )[0]
    assert "NativeFrameBundledResources.apply()" in ensure_ready
    assert ensure_ready.index(
        "NativeFrameBundledResources.apply()"
    ) < ensure_ready.index("ghostty_init(")

    deinit_block = source.split("  deinit {\n", 1)[1].split("  func teardown()", 1)[0]
    assert "NotificationCenter.default.removeObserver(observer)" in deinit_block
    assert deinit_block.count("unregisterView(address: remainingAddress)") == 2
    queued = deinit_block.split("DispatchQueue.main.async {", 1)[1]
    assert queued.index(
        "guard NativeFrameGhosttyRuntime.shared.app != nil else { return }"
    ) < queued.index("ghostty_surface_free(ptr)")
