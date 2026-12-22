"""The npm launcher follows the product release and delegates to the site install."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
PACKAGE_RELATIVE = Path("distribution/npm/package.json")
PACKAGE = ROOT / PACKAGE_RELATIVE.parent
VERSION_SCRIPT = ROOT / "scripts/version_bump.py"
BIN = "bin/vibecrafted-npm.cjs"
WORKFLOW = ROOT / ".github/workflows/npm-publish.yml"


def test_npm_manifest_matches_product_version() -> None:
    manifest = json.loads((ROOT / PACKAGE_RELATIVE).read_text())
    assert manifest["version"] == (ROOT / "VERSION").read_text().strip()
    assert manifest["name"] == "vibecrafted"
    assert manifest["bin"] == {"vibecrafted-npm": BIN}
    for key in ("scripts", "dependencies", "optionalDependencies", "peerDependencies"):
        assert not manifest.get(key), key
    assert (PACKAGE / "LICENSE").read_bytes() == (ROOT / "LICENSE").read_bytes()


def test_product_version_gate_rejects_npm_drift_and_bump_updates_it(
    tmp_path: Path,
) -> None:
    # A complete Python projection group with no optional Rust manifests.
    product = "4.6.1"
    projections = {
        "VERSION": f"{product}\n",
        "vibecrafted-core/pyproject.toml": f'[project]\nversion = "{product}"\n',
        "vibecrafted-core/vibecrafted_core/runtime/container-python/pyproject.toml": (
            f'[project]\nversion = "{product}"\n'
        ),
        "vibecrafted-mcp/pyproject.toml": f'[project]\nversion = "{product}"\n',
        "vibecrafted-core/vibecrafted_core/VERSION": f"{product}\n",
        "vibecrafted-mcp/vibecrafted_mcp/VERSION": f"{product}\n",
    }
    for relative, content in projections.items():
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)

    package = tmp_path / PACKAGE_RELATIVE
    package.parent.mkdir(parents=True)
    package.write_text(json.dumps({"name": "vibecrafted", "version": "0.1.0"}))
    command = [sys.executable, str(VERSION_SCRIPT)]
    for operation in ("--check", "patch"):
        rejected = subprocess.run(
            [*command, operation],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            check=False,
        )
        assert rejected.returncode == 2
        assert f"{PACKAGE_RELATIVE}=0.1.0" in rejected.stderr
        assert (tmp_path / "VERSION").read_text().strip() == product

    package.write_text(json.dumps({"name": "vibecrafted", "version": product}))
    subprocess.run([*command, "patch"], cwd=tmp_path, check=True)
    subprocess.run([*command, "--check"], cwd=tmp_path, check=True)
    assert json.loads(package.read_text()) == {
        "name": "vibecrafted",
        "version": "4.6.2",
    }


@pytest.mark.skipif(shutil.which("npm") is None, reason="npm is required to pack")
def test_npm_pack_has_only_the_launcher_and_metadata(tmp_path: Path) -> None:
    result = subprocess.run(
        [
            "npm",
            "pack",
            "--dry-run",
            "--ignore-scripts",
            "--json",
            "--cache",
            str(tmp_path),
        ],
        cwd=PACKAGE,
        capture_output=True,
        text=True,
        check=True,
    )
    (tarball,) = json.loads(result.stdout)
    assert {file["path"] for file in tarball["files"]} == {
        "LICENSE",
        "README.md",
        BIN,
        "package.json",
    }


@pytest.mark.skipif(
    shutil.which("node") is None or sys.platform == "win32",
    reason="POSIX Node launcher required",
)
def test_npm_launcher_forwards_argv_and_exit_or_reports_missing_runtime(
    tmp_path: Path,
) -> None:
    command = [shutil.which("node"), str(PACKAGE / BIN)]
    missing = subprocess.run(
        command,
        env={"PATH": str(tmp_path)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert missing.returncode == 127
    assert missing.stderr == (
        "vibecrafted-npm: Vibecrafted was not found on PATH. "
        "Install it from https://vibecrafted.io and open a new terminal.\n"
    )

    launcher = tmp_path / "vibecrafted"
    launcher.write_text("#!/bin/sh\nprintf '%s\\n' \"$@\"\nexit 23\n")
    launcher.chmod(0o755)
    args = ["capabilities", "two words", "$1;shell"]
    forwarded = subprocess.run(
        [*command, *args],
        env={"PATH": str(tmp_path)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert forwarded.returncode == 23
    assert forwarded.stdout.splitlines() == args


@pytest.mark.skipif(
    shutil.which("npm") is None or sys.platform == "win32",
    reason="POSIX npm packaging required",
)
@pytest.mark.parametrize("release_on_main", [True, False])
def test_publish_packs_main_and_rejects_merged_side_branch_tip(
    tmp_path: Path, release_on_main: bool
) -> None:
    workflow = yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)
    jobs = workflow["jobs"]
    assert set(workflow["on"]) == {"workflow_dispatch"}
    assert workflow["permissions"] == {"contents": "read"}
    assert jobs["publish"]["permissions"] == {"id-token": "write"}
    assert jobs["publish"]["needs"] == "verify-and-pack"
    assert jobs["publish"]["environment"] == "npm-publish"
    assert "permissions" not in jobs["verify-and-pack"]
    verify = jobs["verify-and-pack"]["if"]
    assert "github.repository == 'Loctree/vibecrafted'" in verify
    assert "github.ref == 'refs/heads/main'" in verify
    assert "github.ref_protected" in verify
    steps = jobs["verify-and-pack"]["steps"]
    recipe = next(step["run"] for step in steps if "RELEASE_TAG" in step.get("env", {}))

    def git(*args: str) -> str:
        return subprocess.check_output(
            [
                "git",
                "-c",
                "user.name=Fixture",
                "-c",
                "user.email=fixture@example.invalid",
                "-c",
                "commit.gpgsign=false",
                "-c",
                "tag.gpgsign=false",
                *args,
            ],
            cwd=tmp_path,
            text=True,
            stderr=subprocess.PIPE,
        ).strip()

    version = (ROOT / "VERSION").read_text().strip()
    tag = f"v{version}"
    git("init", "--initial-branch=main")
    shutil.copytree(PACKAGE, tmp_path / PACKAGE_RELATIVE.parent)
    shutil.copy(ROOT / "LICENSE", tmp_path)
    shutil.copy(ROOT / "VERSION", tmp_path)
    git("add", ".")
    git("commit", "-m", "Product sources")
    git("switch", "-c", "side")
    git("commit", "--allow-empty", "-m", "Side commit")
    if not release_on_main:
        git("tag", tag)
    git("switch", "main")
    git("merge", "--no-ff", "-m", "Reviewed merge", "side")
    if release_on_main:
        git("tag", tag)
    result = subprocess.run(
        ["bash", "-e", "-o", "pipefail", "-c", recipe],
        cwd=tmp_path,
        env=dict(
            os.environ,
            RELEASE_TAG=tag,
            RUNNER_TEMP=str(tmp_path),
            GITHUB_SHA=git("rev-parse", "HEAD"),
        ),
        capture_output=True,
        text=True,
        check=False,
    )
    tarball = tmp_path / "vibecrafted.tgz"
    if release_on_main:
        assert result.returncode == 0, result.stdout + result.stderr
        assert tarball.is_file()
    else:
        assert result.returncode == 1
        assert "first-parent commit on main" in result.stdout
        assert not tarball.exists()


@pytest.mark.skipif(
    shutil.which("node") is None or sys.platform == "win32",
    reason="POSIX Node required for the publish preflight",
)
@pytest.mark.parametrize(
    ("reviewers", "branch", "accepted"),
    [
        (None, "main", False),
        ([], "main", False),
        ([{}], "release/*", False),
        ([{}], "main", True),
    ],
)
def test_publish_preflight_requires_a_reviewed_main_environment(
    tmp_path: Path, reviewers: list[dict] | None, branch: str, accepted: bool
) -> None:
    workflow = yaml.load(WORKFLOW.read_text(), Loader=yaml.BaseLoader)
    steps = workflow["jobs"]["verify-and-pack"]["steps"]
    recipe = next(
        step["run"]
        for step in steps
        if step.get("name") == "Require the npm deployment review gate"
    )
    curl = tmp_path / "curl"
    curl.write_text(
        '#!/bin/sh\ncase "$*" in\n'
        '  */npm-publish/deployment-branch-policies) printf "%s" "$POLICIES" ;;\n'
        '  */npm-publish) test -n "$ENVIRONMENT" && printf "%s" "$ENVIRONMENT" ;;\n'
        "  *) exit 2 ;;\nesac\n"
    )
    curl.chmod(0o755)
    environment = (
        json.dumps(
            {
                "protection_rules": [
                    {"type": "required_reviewers", "reviewers": reviewers}
                ]
            }
        )
        if reviewers is not None
        else ""
    )
    policies = json.dumps(
        {"total_count": 1, "branch_policies": [{"name": branch, "type": "branch"}]}
    )
    result = subprocess.run(
        ["bash", "-e", "-o", "pipefail", "-c", recipe],
        env=dict(
            os.environ,
            PATH=f"{tmp_path}:{os.environ['PATH']}",
            ENVIRONMENT=environment,
            POLICIES=policies,
        ),
        capture_output=True,
        text=True,
        check=False,
    )
    assert (result.returncode == 0) is accepted, result.stdout + result.stderr
