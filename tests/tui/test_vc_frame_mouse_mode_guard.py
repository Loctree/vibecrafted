"""Regression tests for vc-frame mouse_mode guard in installer and doctor.

Covers the 2026-12-30 onboarding regression where `vc-frame onboard` wrote
`preferences.mouse_mode = false` into `~/.config/vibecrafted/vc-frame/config.toml`,
silently overriding `mouse_mode true` in `config.kdl`, killing clickable
Sessions rail/tabs/buttons, and turning wheel scroll into Up/Down arrow keys.
"""

from __future__ import annotations

import importlib.util
import sys
import tomllib
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]


def _load_installer():
    spec = importlib.util.spec_from_file_location(
        "vetcoders_install_mouse_guard",
        REPO_ROOT / "scripts" / "vetcoders_install.py",
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _load_doctor():
    core_dir = str(REPO_ROOT / "vibecrafted-core")
    if core_dir not in sys.path:
        sys.path.insert(0, core_dir)
    from vibecrafted_core import doctor

    return doctor


def test_user_prefs_mouse_mode_repair_heals_false_preserving_comments(
    tmp_path: Path,
) -> None:
    installer = _load_installer()
    config_toml = tmp_path / "config.toml"
    config_toml.write_text(
        "# vc-frame operator preferences\n"
        "[onboarding]\n"
        "completed = true\n"
        'completed_at = "2026-12-29T13:34:46Z"\n'
        "version = 1\n\n"
        "[preferences]\n"
        "# keep my comment\n"
        'theme = "monochrome"\n'
        "mouse_mode = false\n"
        "pane_frames = true\n"
        "copy_on_select = true\n"
        "simplified_ui = true\n",
        encoding="utf-8",
    )

    repaired, error = installer._vc_frame_user_prefs_mouse_mode_repair(config_toml)
    assert error is None
    assert repaired is not None
    assert "# keep my comment" in repaired
    parsed = tomllib.loads(repaired)
    assert parsed["onboarding"]["completed"] is True
    assert parsed["preferences"]["theme"] == "monochrome"
    assert parsed["preferences"]["mouse_mode"] is True
    assert parsed["preferences"]["pane_frames"] is True
    assert parsed["preferences"]["simplified_ui"] is True


def test_user_prefs_mouse_mode_repair_noop_when_absent_or_true(
    tmp_path: Path,
) -> None:
    installer = _load_installer()
    missing = tmp_path / "config.toml"
    assert installer._vc_frame_user_prefs_mouse_mode_repair(missing) == (None, None)

    missing.write_text(
        "[onboarding]\ncompleted = true\n\n[preferences]\nmouse_mode = true\n",
        encoding="utf-8",
    )
    assert installer._vc_frame_user_prefs_mouse_mode_repair(missing) == (None, None)


def test_user_prefs_mouse_mode_repair_rejects_symlink_and_invalid_toml(
    tmp_path: Path,
) -> None:
    installer = _load_installer()
    target = tmp_path / "real.toml"
    target.write_text("[preferences]\nmouse_mode = false\n", encoding="utf-8")
    link = tmp_path / "config.toml"
    link.symlink_to(target)

    repaired, error = installer._vc_frame_user_prefs_mouse_mode_repair(link)
    assert repaired is None
    assert error is not None and "aliased" in error

    broken = tmp_path / "broken.toml"
    broken.write_text("[preferences\nmouse_mode = false\n", encoding="utf-8")
    repaired, error = installer._vc_frame_user_prefs_mouse_mode_repair(broken)
    assert repaired is None
    assert error is not None and "invalid" in error


def test_doctor_flags_mouse_mode_disabled_in_config_toml_and_kdl(
    tmp_path: Path,
) -> None:
    doctor = _load_doctor()
    product_config = tmp_path / ".config" / "vibecrafted"
    view = product_config / "vc-frame"
    view.mkdir(parents=True)
    (view / "config.kdl").write_text(
        "mouse_mode true\nsupport_kitty_keyboard_protocol true\n",
        encoding="utf-8",
    )
    (view / "config.toml").write_text(
        "[onboarding]\ncompleted = true\n\n[preferences]\nmouse_mode = false\n",
        encoding="utf-8",
    )

    findings = doctor._vc_frame_interaction_contract_findings(
        view, repair="run Repair Runtime"
    )
    mouse_fails = [
        f
        for f in findings
        if f.component == "vc-frame:mouse-mode" and f.level == "fail"
    ]
    assert len(mouse_fails) == 1
    assert "preferences.mouse_mode = false" in mouse_fails[0].message

    # Restoring mouse_mode = true clears the config.toml failure.
    (view / "config.toml").write_text(
        "[onboarding]\ncompleted = true\n\n[preferences]\nmouse_mode = true\n",
        encoding="utf-8",
    )
    assert (
        doctor._vc_frame_interaction_contract_findings(
            view, repair="run Repair Runtime"
        )
        == []
    )

    # Disabling mouse_mode or kitty protocol directly in config.kdl also fails.
    (view / "config.kdl").write_text(
        "mouse_mode false\nsupport_kitty_keyboard_protocol false\n",
        encoding="utf-8",
    )
    kdl_fails = [
        f
        for f in doctor._vc_frame_interaction_contract_findings(
            view, repair="run Repair Runtime"
        )
        if f.component == "vc-frame:mouse-mode" and f.level == "fail"
    ]
    assert len(kdl_fails) == 2


def test_doctor_flags_drifted_terminal_policy(tmp_path: Path) -> None:
    doctor = _load_doctor()
    product_config = tmp_path / ".config" / "vibecrafted"
    view = product_config / "vc-frame"
    view.mkdir(parents=True)
    (view / "config.kdl").write_text(
        "mouse_mode true\nsupport_kitty_keyboard_protocol true\n",
        encoding="utf-8",
    )
    policy = product_config / "terminal-policy.toml"
    policy.write_text(
        '[window]\noption_as_alt = "None"\n[mouse]\nbindings = []\n',
        encoding="utf-8",
    )

    findings = doctor._vc_frame_interaction_contract_findings(
        view, repair="run Repair Runtime"
    )
    terminal_warns = [f for f in findings if f.component == "vc-terminal:policy"]
    assert len(terminal_warns) == 3

    # Shipped canonical policy produces zero warnings.
    canonical = (REPO_ROOT / "config" / "vc-terminal" / "vibecrafted.toml").read_text(
        encoding="utf-8"
    )
    policy.write_text(canonical, encoding="utf-8")
    assert (
        doctor._vc_frame_interaction_contract_findings(
            view, repair="run Repair Runtime"
        )
        == []
    )
