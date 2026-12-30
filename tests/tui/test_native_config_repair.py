"""Contract for how the App reads the configuration owner.

Repair Runtime used to mean one thing: republish this App's bundled Runtime
Pack. Configuration drift therefore had no proportionate remedy, and when the
installer refused, the App rendered whatever the installer had printed —
including a Python traceback — into a modal.

These tests pin the replacement. The App decodes one typed envelope
(``vibecrafted.config-repair.v1``) from the installed generation's own
installer, renders counts, file names, reasons and backup locations, and turns
anything it cannot understand into a short bounded sentence. It never renders
a traceback, and it never reads a failure as permission to rewrite anything.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
POLICY = (
    REPO_ROOT
    / "vibecrafted-app"
    / "shell-agent"
    / "app"
    / "Vibecrafted"
    / "ServerMenuPolicy.swift"
)

MAIN_SWIFT = r'''
import Foundation

func emit(_ text: String) { print(text.replacingOccurrences(of: "\n", with: " ⏎ ")) }

func envelope(_ json: String) -> Data { json.data(using: .utf8)! }

let healthy = envelope(#"""
{"schema": "vibecrafted.config-repair.v1", "status": "healthy", "mode": "apply",
 "reason": "", "generation": "4.3.1+g381c6b8b", "repaired": 0, "conflicts": 0,
 "rolled_back": false, "at": "2026-09-08T11:00:00+00:00",
 "files": [{"path": "/Users/tester/.config/vibecrafted/vc-frame/config.kdl",
            "action": "unchanged", "reason": "", "backup": ""}]}
"""#)

let repairable = envelope(#"""
{"schema": "vibecrafted.config-repair.v1", "status": "repairable", "mode": "plan",
 "reason": "", "generation": "4.3.1+g381c6b8b", "repaired": 0, "conflicts": 0,
 "rolled_back": false, "at": "2026-09-08T11:00:00+00:00",
 "files": [{"path": "/Users/tester/.config/vibecrafted/vc-frame/config.kdl",
            "action": "repair",
            "reason": "shipped defaults for the selected generation were never merged into this preference",
            "backup": ""},
           {"path": "/Users/tester/.config/vibecrafted/terminal-policy.toml",
            "action": "unchanged", "reason": "", "backup": ""}]}
"""#)

let repaired = envelope(#"""
{"schema": "vibecrafted.config-repair.v1", "status": "repaired", "mode": "apply",
 "reason": "", "generation": "4.3.1+g381c6b8b", "repaired": 2, "conflicts": 0,
 "rolled_back": true, "at": "2026-09-08T11:00:00+00:00",
 "files": [{"path": "/Users/tester/.config/vibecrafted/vc-frame/config.kdl",
            "action": "repaired", "reason": "shipped defaults changed", "backup": ""},
           {"path": "/Users/tester/.config/vibecrafted/terminal-policy.toml",
            "action": "seeded", "reason": "product preference is missing", "backup": ""}]}
"""#)

let conflict = envelope(#"""
{"schema": "vibecrafted.config-repair.v1", "status": "conflict", "mode": "apply",
 "reason": "product configuration needs an explicit choice",
 "generation": "4.3.1+g381c6b8b", "repaired": 0, "conflicts": 1,
 "rolled_back": false, "at": "2026-09-08T11:00:00+00:00",
 "files": [{"path": "/Users/tester/.config/vibecrafted/vc-frame/config.kdl",
            "action": "conflict", "reason": "KDL structure is unbalanced",
            "backup": "/Users/tester/.local/share/vibecrafted/.installer-backups/drift-1/config.kdl"}]}
"""#)

let wrongSchema = envelope(#"{"schema": "vibecrafted.config-repair.v9", "status": "healthy"}"#)

let traceback = """
Traceback (most recent call last):
  File "/Users/tester/.local/share/vibecrafted/releases/4.3.1/scripts/vetcoders_install.py", line 15677, in _assert
    raise ValueError("KDL edit changes nested or structural content")
          ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
ValueError: KDL edit changes nested or structural content
""".data(using: .utf8)!

let downgradeRefusal = """
Xcode: stable (/Applications/Xcode.app/Contents/Developer)
Traceback (most recent call last):
  File "/Applications/Vibecrafted.app/Contents/Resources/runtime-pack/scripts/vetcoders_install.py", line 30102, in _runtime_install
    _refuse_runtime_pack_downgrade(
    ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~^
        payload_root,
        ^^^^^^^^^^^^^
        runtime_home,
        ^^^^^^^^^^^^^
        allow_older=bool(getattr(args, "allow_older_runtime", False)),
        ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
    )
    ^
  File "/Applications/Vibecrafted.app/Contents/Resources/runtime-pack/scripts/vetcoders_install.py", line 29258, in _refuse_runtime_pack_downgrade
    raise RuntimeError(
    ...<2 lines>...
    )
RuntimeError: refusing to replace a newer active runtime with an older Runtime Pack (an upgrade never takes the Founder's tools backwards):
  candidate Runtime Pack 4.5.2+g62253a16 was built 20261108, active generation 4.5.2+g22a646b9 was built 20261114
  vibecrafted: 22a646b9 -> 62253a16
""".data(using: .utf8)!

let preferenceConflict = envelope(#"""
{"schema": "vibecrafted.preference-conflict.v1", "status": "conflict",
 "message": "Your terminal-policy.toml overlaps the new defaults on terminal.shell. The previously verified runtime is still selected.",
 "previous_runtime_available": true, "previous_runtime_version": "9.9.9+a",
 "choices": ["keep-current", "use-incoming"],
 "files": [{"path": "/Users/tester/.config/vibecrafted/terminal-policy.toml",
            "reason": "settings conflict with changed shipped defaults: terminal.shell",
            "settings": ["terminal.shell"], "choices": ["keep-current", "use-incoming"],
            "current_sha256": "aa", "incoming_sha256": "bb", "backup": "/backups/policy",
            "mergeable": true}]}
"""#)

func label(_ outcome: ConfigRepairOutcome) -> String {
  switch outcome {
  case .healthy: return "healthy"
  case .repairable: return "repairable"
  case .repaired: return "repaired"
  case .conflict: return "conflict"
  case .absent: return "absent"
  case .unusable: return "unusable"
  }
}

func detail(_ outcome: ConfigRepairOutcome) -> String {
  switch outcome {
  case .healthy(let e), .repairable(let e), .repaired(let e), .conflict(let e):
    return configRepairSummary(e)
  case .absent(let reason), .unusable(let reason):
    return reason
  }
}

func advisory(_ outcome: ConfigRepairOutcome) -> String {
  switch outcome {
  case .healthy(let e), .repairable(let e), .repaired(let e), .conflict(let e):
    return configRepairAdvisory(e) ?? "<none>"
  default: return "<none>"
  }
}

let scenario = CommandLine.arguments.count > 1 ? CommandLine.arguments[1] : ""
switch scenario {
case "healthy", "repairable", "repaired", "conflict":
  let payload = ["healthy": healthy, "repairable": repairable,
                 "repaired": repaired, "conflict": conflict][scenario]!
  let status: Int32 = scenario == "conflict" ? 2 : 0
  let outcome = decodeConfigRepair(
    stdout: payload, stderr: Data(), terminationStatus: status, clean: true)
  emit(label(outcome))
  emit(detail(outcome))
  emit(advisory(outcome))
case "schema":
  let outcome = decodeConfigRepair(
    stdout: wrongSchema, stderr: Data(), terminationStatus: 0, clean: true)
  emit(label(outcome))
  emit(detail(outcome))
case "traceback":
  let outcome = decodeConfigRepair(
    stdout: Data(), stderr: traceback, terminationStatus: 1, clean: true)
  emit(label(outcome))
  emit(detail(outcome))
  emit("length=\(detail(outcome).count)")
case "legacy":
  // A generation installed before `runtime-repair` existed answers with
  // argparse usage on stderr and exit 2 — the real shape of the upgrade path.
  let usage = """
usage: vetcoders_install.py [-h] {install,doctor,list,layout,uninstall,restore,runtime-install,runtime-resolve,runtime-uninstall} ...
vetcoders_install.py: error: argument command: invalid choice: 'runtime-repair'
""".data(using: .utf8)!
  let outcome = decodeConfigRepair(
    stdout: Data(), stderr: usage, terminationStatus: 2, clean: true)
  emit(label(outcome))
  emit(detail(outcome))
case "killed":
  let outcome = decodeConfigRepair(
    stdout: Data(), stderr: Data(), terminationStatus: 0, clean: false)
  emit(label(outcome))
  emit(detail(outcome))
case "arguments":
  let installer = URL(fileURLWithPath: "/gen/scripts/vetcoders_install.py")
  let home = URL(fileURLWithPath: "/Users/tester/.local/share/vibecrafted", isDirectory: true)
  emit(runtimeRepairArguments(installer: installer, runtimeHome: home, plan: true)
    .joined(separator: " "))
  emit(runtimeRepairArguments(installer: installer, runtimeHome: home, plan: false)
    .joined(separator: " "))
case "caret":
  let excerpt = boundedResolverDiagnostic(stdout: Data(), stderr: traceback, limit: 240)
  emit(excerpt)
  emit(isTracebackCaret("          ^^^^^") ? "caret" : "kept")
case "downgrade-refusal":
  // The real reinstall path: a clean exit 1 whose stderr is the traceback.
  let failure = runtimePackInstallerFailureDetail(
    stdout: Data(), stderr: downgradeRefusal, terminationStatus: 1, clean: true,
    timedOut: false)
  emit(failure)
  let refused = runtimeReinstallFailurePresentation(failure)
  emit(refused.title)
  emit(refused.critical ? "critical" : "calm")
  emit(refused.detail.replacingOccurrences(of: "\n", with: " | "))
  let other = runtimeReinstallFailurePresentation("the Runtime Pack installer exited 1: disk full")
  emit(other.title)
  emit(other.critical ? "critical" : "calm")
case "downgrade-refusal-stdin":
  let raw = FileHandle.standardInput.readDataToEndOfFile()
  let failure = runtimePackInstallerFailureDetail(
    stdout: Data(), stderr: raw, terminationStatus: 1, clean: true,
    timedOut: false)
  emit(failure)
  let refused = runtimeReinstallFailurePresentation(failure)
  emit(refused.title)
  emit(refused.critical ? "critical" : "calm")
  emit(refused.detail.replacingOccurrences(of: "\n", with: " | "))
case "written-refusal":
  let written = """
Checking the Runtime Pack signature
  carrier 4.6.0+gaaaaaaaa
vc-terminal requires macOS; omit this target on linux. Resolve this refusal and retry Upgrade.
""".data(using: .utf8)!
  emit(runtimePackInstallerFailureDetail(
    stdout: Data(), stderr: written, terminationStatus: 1, clean: true, timedOut: false))
  emit(runtimePackInstallerFailureDetail(
    stdout: Data(), stderr: written, terminationStatus: 9, clean: false, timedOut: false))
case "preference-conflict":
  let decoded = decodePreferenceConflict(from: preferenceConflict)!
  emit(preferenceConflictSummary(decoded))
  emit(preferenceResolutionChoice(from: decoded, action: "keep-current")?.action ?? "none")
  emit(preferenceResolutionChoice(from: decoded, action: "use-incoming")?.action ?? "none")
  emit(decoded.previousRuntimeAvailable == true ? "previous-ready" : "no-prior")
case "reinstall-unresolved", "reinstall-absent", "reinstall-current",
     "reinstall-upgrade", "reinstall-republish", "reinstall-service",
     "reinstall-same-version-other-source":
  let resolution: RuntimeResolution<String>
  switch scenario {
  case "reinstall-unresolved": resolution = .unusable("receipt could not be read")
  case "reinstall-absent": resolution = .absent("neither identity document exists")
  case "reinstall-upgrade": resolution = .ready("4.3.1+gaaaaaaaa")
  case "reinstall-same-version-other-source": resolution = .ready("4.3.2+gbbbbbbbb")
  default: resolution = .ready("4.3.2+gaaaaaaaa")
  }
  let presentation = runtimeReinstallPresentation(
    resolution: resolution, carrierGeneration: "4.3.2+gaaaaaaaa",
    configuration: "Configuration inspection found no changes to make.",
    serviceFailure: scenario == "reinstall-service" ? "receipt admission refused" : nil,
    explicitRepublish: scenario == "reinstall-republish")
  emit(presentation.title)
  emit(presentation.actionTitle ?? "<none>")
  emit(presentation.detail)
default:
  emit("unknown scenario")
}
'''


@pytest.fixture(scope="module")
def policy_binary(tmp_path_factory: pytest.TempPathFactory) -> Path:
    swiftc = shutil.which("swiftc")
    if swiftc is None:
        pytest.skip("swiftc is required for the native config repair contract")
    build = tmp_path_factory.mktemp("config-repair-policy")
    main = build / "main.swift"
    main.write_text(MAIN_SWIFT, encoding="utf-8")
    binary = build / "config-repair-policy"
    subprocess.run(
        [swiftc, str(POLICY), str(main), "-o", str(binary)],
        check=True,
        cwd=REPO_ROOT,
    )
    return binary


def _run(binary: Path, scenario: str) -> list[str]:
    return subprocess.run(
        [str(binary), scenario], check=True, capture_output=True, text=True
    ).stdout.splitlines()


def test_healthy_configuration_offers_nothing_to_do(policy_binary: Path) -> None:
    """A valid configuration must not invite the operator to change anything."""
    label, summary, advisory = _run(policy_binary, "healthy")
    assert label == "healthy"
    assert "already matches generation 4.3.1+g381c6b8b" in summary
    assert "Nothing was changed" in summary
    assert advisory == "<none>"


def test_a_plan_reads_as_an_invitation_not_as_a_completed_change(
    policy_binary: Path,
) -> None:
    label, summary, advisory = _run(policy_binary, "repairable")
    assert label == "repairable"
    assert "Nothing has been changed yet" in summary
    # The one drifted file is named; the unchanged one is not noise.
    assert "config.kdl — repair" in summary
    assert "terminal-policy.toml" not in summary
    assert advisory == "Configuration drift in 1 file(s) — use Repair Runtime…"


def test_a_repair_reports_counts_and_the_rollback_it_performed(
    policy_binary: Path,
) -> None:
    label, summary, _ = _run(policy_binary, "repaired")
    assert label == "repaired"
    assert "Repaired 2 configuration file(s)" in summary
    assert "interrupted configuration publication was rolled back" in summary
    assert "config.kdl — repaired" in summary
    assert "terminal-policy.toml — seeded" in summary


def test_a_conflict_names_the_preserved_copy_and_publishes_nothing(
    policy_binary: Path,
) -> None:
    label, summary, advisory = _run(policy_binary, "conflict")
    assert label == "conflict"
    assert "1 configuration file(s) need your choice" in summary
    assert "nothing was published" in summary
    assert "KDL structure is unbalanced" in summary
    assert ".installer-backups/drift-1/config.kdl" in summary
    assert advisory == "1 configuration file(s) need your choice — use Repair Runtime…"


def test_an_installer_traceback_never_reaches_the_dialog(policy_binary: Path) -> None:
    """The incident in one assertion: no raw Python traceback in a normal dialog."""
    label, summary, length = _run(policy_binary, "traceback")
    assert label == "unusable"
    assert "Traceback (most recent call last)" not in summary
    assert summary.startswith("the configuration owner exited 1")
    assert int(length.removeprefix("length=")) <= 300


def test_an_unknown_schema_is_refused_rather_than_guessed(policy_binary: Path) -> None:
    label, summary = _run(policy_binary, "schema")
    assert label == "unusable"
    assert "vibecrafted.config-repair.v9" in summary


def test_a_killed_owner_is_unusable_not_absent(policy_binary: Path) -> None:
    """`unusable` must never degrade into "nothing is installed": that reading
    is what turns a bad read into an automatic overwrite."""
    label, summary = _run(policy_binary, "killed")
    assert label == "unusable"
    assert "did not exit cleanly" in summary


def test_a_generation_without_the_verb_degrades_to_unusable(
    policy_binary: Path,
) -> None:
    """The upgrade path: an older installation cannot answer, and says so.

    `unusable` is the only safe reading — it sends the operator to the Runtime
    Pack reinstall, which is exactly the remedy an installation predating the
    verb actually needs. Reading it as `absent` would authorise an overwrite.
    """
    label, summary = _run(policy_binary, "legacy")
    assert label == "unusable"
    assert "no readable result" in summary
    assert "invalid choice: 'runtime-repair'" in summary


def test_the_plan_invocation_is_read_only_by_construction(policy_binary: Path) -> None:
    plan, apply = _run(policy_binary, "arguments")
    assert plan == (
        "-B /gen/scripts/vetcoders_install.py runtime-repair "
        "--runtime-home /Users/tester/.local/share/vibecrafted --json --plan"
    )
    assert apply == (
        "-B /gen/scripts/vetcoders_install.py runtime-repair "
        "--runtime-home /Users/tester/.local/share/vibecrafted --json"
    )


def test_caret_tails_never_reach_the_dialog(policy_binary: Path) -> None:
    excerpt, marker = _run(policy_binary, "caret")
    assert "Traceback" not in excerpt
    assert "^^^^" not in excerpt
    assert "KDL edit changes nested or structural content" in excerpt
    assert marker == "caret"


def test_an_older_carrier_refusal_reads_as_a_fact_not_as_a_crash(
    policy_binary: Path,
) -> None:
    """Python 3.13 prints a multi-line call as several source lines."""
    excerpt, title, tone, detail, other_title, other_tone = _run(
        policy_binary, "downgrade-refusal"
    )
    # excerpt is what runtimePackInstallerResult throws for this clean exit 1.
    for leak in ("payload_root", "allow_older=", "lines>", "raise ", "Traceback"):
        assert leak not in excerpt
    assert excerpt.startswith("the Runtime Pack installer exited 1: ")
    assert "refusing to replace a newer active runtime" in excerpt
    assert "was built 20261108" in excerpt
    assert title == "This App is older than the installed runtime"
    assert tone == "calm"
    assert "Nothing was changed" in detail
    assert "4.5.2+g62253a16 was built 20261108" in detail
    assert "Install a newer Vibecrafted App" in detail
    assert other_title == "Vibecrafted could not reinstall its runtime"
    assert other_tone == "critical"


def test_python_downgrade_refusal_matches_swift_policy_contract(
    policy_binary: Path, tmp_path: Path
) -> None:
    from scripts import vetcoders_install as installer

    runtime_home = tmp_path / "runtime"
    active_root = runtime_home / "releases" / "4.5.2+g22a646b9"
    active_root.mkdir(parents=True)
    (active_root / installer.RUNTIME_PACK_PROVENANCE_NAME).write_text(
        json.dumps(
            {
                "schema": "io.vetcoders.vibecrafted.runtime-pack-provenance.v1",
                "version": "4.5.2+g22a646b9",
                "carrier_basename": "Vibecrafted_RuntimePack_4.5.2-20261114-22a646b9-darwin-arm64.tar.gz",
                "source_revisions": {"vibecrafted": "22a646b9" * 5},
            }
        ),
        encoding="utf-8",
    )
    (runtime_home / "active.json").write_text(
        json.dumps({"runtime_root": str(active_root), "version": "4.5.2+g22a646b9"}),
        encoding="utf-8",
    )
    candidate = tmp_path / "candidate"
    candidate.mkdir()
    (candidate / installer.RUNTIME_PACK_PROVENANCE_NAME).write_text(
        json.dumps(
            {
                "schema": "io.vetcoders.vibecrafted.runtime-pack-provenance.v1",
                "version": "4.5.2+g62253a16",
                "carrier_basename": "Vibecrafted_RuntimePack_4.5.2-20261108-62253a16-darwin-arm64.tar.gz",
                "source_revisions": {"vibecrafted": "62253a16" * 5},
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(RuntimeError) as exc_info:
        installer._refuse_runtime_pack_downgrade(candidate, runtime_home)
    message = str(exc_info.value)
    assert "Founder's" not in message
    assert "\n" not in message
    assert (
        "refusing to replace a newer active runtime with an older Runtime Pack"
        in message
    )
    stderr_payload = f"RuntimeError: {message}\n"
    proc = subprocess.run(
        [str(policy_binary), "downgrade-refusal-stdin"],
        input=stderr_payload,
        check=True,
        capture_output=True,
        text=True,
    )
    excerpt, title, tone, detail = proc.stdout.splitlines()
    assert "Founder's" not in excerpt
    assert "4.5.2+g62253a16 was built 20261108" in detail
    assert "4.5.2+g22a646b9 was built 20261114" in detail
    assert title == "This App is older than the installed runtime"
    assert tone == "calm"
    assert "Nothing was changed" in detail


def test_a_refusal_the_installer_writes_is_shown_as_written(
    policy_binary: Path,
) -> None:
    """Only a run that never reached a verdict is described by the App."""
    written, killed = _run(policy_binary, "written-refusal")
    assert written == (
        "vc-terminal requires macOS; omit this target on linux. "
        "Resolve this refusal and retry Upgrade."
    )
    assert killed.startswith("the Runtime Pack installer exited 9: ")
    assert "Resolve this refusal and retry Upgrade." in killed


def test_preference_conflict_names_settings_and_keeps_a_bound_choice(
    policy_binary: Path,
) -> None:
    summary, keep, incoming, availability = _run(policy_binary, "preference-conflict")
    assert "terminal.shell" in summary
    assert "still selected" in summary
    assert "^^^^" not in summary
    assert "/usr/bin/fish" not in summary
    assert keep == "keep-current"
    assert incoming == "use-incoming"
    assert availability == "previous-ready"


def test_service_repair_does_not_infer_absence_from_missing_launch_contract() -> None:
    delegate = (POLICY.parent / "AppDelegate.swift").read_text(encoding="utf-8")
    assert "No usable runtime is currently installed." not in delegate
    assert "Configuration already matches the installed generation." not in delegate
    offer = delegate.split("private func offerRuntimePackReinstall(", 1)[1].split(
        "private func presentRuntimePackReinstall(", 1
    )[0]
    assert "resolveInstalledRuntime(forceRefresh: true)" in offer
    assert "serviceFailure: detail.message" in delegate


def test_unresolved_runtime_has_a_diagnostic_without_an_upgrade(
    policy_binary: Path,
) -> None:
    title, action, detail = _run(policy_binary, "reinstall-unresolved")
    assert title == "Runtime installation could not be verified"
    assert action == "<none>"
    assert "receipt could not be read" in detail
    assert "No runtime installation was found" not in detail
    assert "Installed generation:" not in detail


def test_positive_absence_offers_installation(policy_binary: Path) -> None:
    title, action, detail = _run(policy_binary, "reinstall-absent")
    assert title == "Install the Vibecrafted runtime from this App?"
    assert action == "Install"
    assert "No runtime installation was found" in detail
    assert "neither identity document exists" in detail


def test_known_current_generation_has_no_implicit_republish(
    policy_binary: Path,
) -> None:
    title, action, detail = _run(policy_binary, "reinstall-current")
    assert title == "Vibecrafted runtime already current"
    assert action == "<none>"
    assert "Installed generation: 4.3.2+gaaaaaaaa" in detail
    assert "This App carries the same generation" in detail
    assert "Republish anyway…" in detail


def test_a_different_hash_of_the_same_version_is_not_an_upgrade(
    policy_binary: Path,
) -> None:
    title, action, detail = _run(policy_binary, "reinstall-same-version-other-source")
    assert title == "Use this App's runtime?"
    assert action == "Use this App runtime"
    assert "Installed generation: 4.3.2+gbbbbbbbb" in detail
    assert "App carrier generation: 4.3.2+gaaaaaaaa" in detail
    assert "refuses to replace a newer runtime" in detail


CONTROLLER_FIXTURE = r"""
import Foundation

struct CanonicalRuntimeInstall {
  let root: URL
  var frame: URL { root.appendingPathComponent("bin/vc-frame") }
}
typealias RuntimeContract = RuntimeResolution<CanonicalRuntimeInstall>
func lifecycleLog(_ text: String) {}
final class FakeWebSession { func retry() {} }
final class FakeCockpitRoster { func updateRuntime(frameExecutable: URL?, environment: [String: String]) {} }
final class FakeX9BusDock { func updateRuntime(environment: [String: String]) {} }
enum FakeAlertResponse { case alertFirstButtonReturn, alertSecondButtonReturn }
final class NSAlert {
  enum Style { case warning, critical }
  static var accept = false
  static var shown: [[String: Any]] = []
  var alertStyle: Style = .warning
  var messageText = ""
  var informativeText = ""
  var buttons: [String] = []
  func addButton(withTitle title: String) { buttons.append(title) }
  func runModal() -> FakeAlertResponse {
    Self.shown.append(["title": messageText, "detail": informativeText, "buttons": buttons])
    return Self.accept ? .alertSecondButtonReturn : .alertFirstButtonReturn
  }
}

final class ControllerFixture {
  struct Identity { let appGeneration: String; let packGeneration: String? }
  struct ControlPlaneReconcileError: Error { let message: String }
  var canonicalInstall: CanonicalRuntimeInstall?
  var canonicalRuntimeEnvironment: [String: String]?
  var cachedResolution: RuntimeContract?
  var nextResolution: RuntimeContract
  var signedCarrierRevisions: (source: String, terminal: String, frame: String)?
  var startupCarrierChoiceOffered = false
  var eyeReconcileProcess: Process?
  var repairInFlight = false
  var runtimeActionPreflight: String?
  var serverActionInFlight: String?
  var runtimeAdvisory: String?
  var workspaceLaunchFailureReported = false
  let webSession = FakeWebSession()
  let cockpitRoster = FakeCockpitRoster()
  let x9busDock = FakeX9BusDock()
  var pendingReconcile: (() -> Void)?
  var installCalls = 0
  var forceRefreshCalls = 0
  let carrier = "4.4.0+g9c03fa38"
  func carrierGeneration() -> String { scenario.contains("nightly") ? "4.7.2-dev" : carrier }
  let scenario: String

  init(_ scenario: String) {
    self.scenario = scenario
    signedCarrierRevisions = ("9c03fa388bcbd5822a43bbcf9caf28536dbe5138", "terminal", "frame")
    let generation = scenario.contains("nightly") ? "4.7.1+g15dce95c"
      : scenario.contains("matching") ? "4.4.0+g9c03fa38" : "4.4.0+g69a6b8e7"
    nextResolution = .ready(CanonicalRuntimeInstall(root: URL(fileURLWithPath: "/fixture/" + generation)))
    if scenario.contains("unusable") && !scenario.contains("became-unusable") {
      nextResolution = .unusable("fixture receipt refused")
    }
    if scenario.contains("missing-carrier") { signedCarrierRevisions = nil }
    if scenario.contains("outdated") { nextResolution = .outdated("4.3.9+g11111111") }
  }
  func currentProductUpdateIdentity() -> Identity {
    Identity(appGeneration: carrier, packGeneration: canonicalInstall?.root.lastPathComponent)
  }
  // Inert pointer boundary: these scenarios never name a trusted active pointer.
  func activeRuntimeGenerationLabel() -> String? { nil }
  func applyResolution(_ resolution: RuntimeContract) -> CanonicalRuntimeInstall? {
    if case .ready(let install) = resolution {
      canonicalInstall = install; canonicalRuntimeEnvironment = [:]; return install
    }
    canonicalInstall = nil; canonicalRuntimeEnvironment = nil; return nil
  }
  func resolveInstalledRuntime(forceRefresh: Bool = false, completion: (RuntimeContract) -> Void) {
    if forceRefresh { forceRefreshCalls += 1 }
    if forceRefresh && scenario.contains("became-current") {
      completion(.ready(CanonicalRuntimeInstall(root: URL(fileURLWithPath: "/fixture/" + carrier))))
      return
    }
    if forceRefresh && scenario.contains("became-unusable") {
      completion(.unusable("fixture changed while resolving"))
      return
    }
    completion(nextResolution)
  }
  func reconcileControlPlaneEye(install: CanonicalRuntimeInstall, environment: [String: String],
    completion: ((Result<Void, ControlPlaneReconcileError>) -> Void)? = nil) {
    if let completion { pendingReconcile = { completion(.success(())) } }
  }
  func installCanonicalRuntime(completion: (Result<CanonicalRuntimeInstall, Error>) -> Void) {
    installCalls += 1
    let install = CanonicalRuntimeInstall(root: URL(fileURLWithPath: "/fixture/" + carrier))
    nextResolution = .ready(install)
    completion(.success(install))
  }
  func updateDeckPresentation() {}
  func renderServerStatus() {}
  func inspectConfigurationAtLaunch() {}
  func ensureFrameWebClient(install: CanonicalRuntimeInstall, environment: [String: String]) {}
  func refreshServerStatus() {}
  func applyRuntimePackMenuState() {}
  func presentPreferenceConflict(_ envelope: PreferenceConflictEnvelope) {}
  func startup() { finishConnectingCommandDeck(with: nextResolution) }
  func finishReconcile() { let callback = pendingReconcile; pendingReconcile = nil; callback?() }
  func healthyRepair() {
    _ = applyResolution(nextResolution)
    presentHealthyRepairResult(note: "Configuration inspection found no changes to make.")
  }

  /// The versioned button on the upgrade card, and every other upgrade entry.
  func upgradeFromCard(showing installed: String) {
    offerRuntimePackReinstall(configuration: "", confirmedUpgrade: installed)
  }
  func upgradeFromMenu() { offerRuntimePackReinstall(configuration: "") }

  // EXACT_PRODUCTION_METHODS
}

let scenario = CommandLine.arguments[1]
NSAlert.accept = scenario.contains("accept")
let controller = ControllerFixture(scenario)
var beforeFinish = 0
if scenario.hasPrefix("card-stale") {
  controller.upgradeFromCard(showing: "4.3.8+g22222222")
} else if scenario.hasPrefix("card") {
  controller.upgradeFromCard(showing: "4.3.9+g11111111")
} else if scenario.hasPrefix("menu") {
  controller.upgradeFromMenu()
} else if scenario.hasPrefix("repair") {
  controller.healthyRepair()
} else {
  controller.startup()
  beforeFinish = NSAlert.shown.count
  controller.finishReconcile()
  if scenario.contains("repeat") { controller.startup(); controller.finishReconcile() }
}
let result: [String: Any] = ["before_reconcile_finish": beforeFinish,
  "alerts": NSAlert.shown, "install_calls": controller.installCalls,
  "force_refresh_calls": controller.forceRefreshCalls]
print(String(data: try! JSONSerialization.data(withJSONObject: result, options: [.sortedKeys]), encoding: .utf8)!)
"""


def _production_method(source: str, name: str) -> str:
    start = source.index(f"private func {name}(")
    opening = source.index("{", start)
    depth = 1
    end = opening + 1
    while depth:
        depth += (source[end] == "{") - (source[end] == "}")
        end += 1
    return source[start:end]


@pytest.fixture(scope="module")
def carrier_controller_binary(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Execute production controller methods with inert alert/owner boundaries."""
    swiftc = shutil.which("swiftc")
    if swiftc is None:
        pytest.skip("swiftc is required for the native carrier contract")
    build = tmp_path_factory.mktemp("carrier-controller")
    delegate = (POLICY.parent / "AppDelegate.swift").read_text(encoding="utf-8")
    methods = "\n".join(
        _production_method(delegate, name)
        for name in (
            "finishConnectingCommandDeck",
            "presentHealthyRepairResult",
            "offerRuntimePackReinstall",
            "presentRuntimePackReinstall",
        )
    )
    main = build / "main.swift"
    main.write_text(
        CONTROLLER_FIXTURE.replace("// EXACT_PRODUCTION_METHODS", methods),
        encoding="utf-8",
    )
    binary = build / "carrier-controller"
    subprocess.run(
        [
            swiftc,
            str(POLICY),
            str(POLICY.parent / "RuntimePackMenuPolicy.swift"),
            str(main),
            "-o",
            str(binary),
        ],
        check=True,
        cwd=REPO_ROOT,
        timeout=60,
    )
    return binary


def _controller(binary: Path, scenario: str) -> dict:
    result = subprocess.run(
        [str(binary), scenario], check=True, capture_output=True, text=True, timeout=5
    )
    return json.loads(result.stdout)


@pytest.mark.parametrize("entry", ["startup", "repair"])
def test_verified_same_version_mismatch_has_explicit_choice(
    carrier_controller_binary, entry
):
    result = _controller(carrier_controller_binary, entry + "-cancel")
    assert result["install_calls"] == 0
    assert result["force_refresh_calls"] == 1
    assert len(result["alerts"]) == 1
    alert = result["alerts"][0]
    assert alert["buttons"] == ["Cancel", "Use this App runtime"]
    assert "4.4.0+g69a6b8e7" in alert["detail"]
    assert "4.4.0+g9c03fa38" in alert["detail"]


def test_nightly_startup_skips_the_carrier_even_with_a_signed_revision(
    carrier_controller_binary,
):
    result = _controller(carrier_controller_binary, "startup-nightly-accept-repeat")
    assert result["alerts"] == []
    assert result["install_calls"] == result["force_refresh_calls"] == 0


def test_startup_choice_waits_for_reconcile_and_cancel_is_once(
    carrier_controller_binary,
):
    result = _controller(carrier_controller_binary, "startup-cancel-repeat")
    assert result["before_reconcile_finish"] == 0
    assert len(result["alerts"]) == 1
    assert result["install_calls"] == 0


@pytest.mark.parametrize("entry", ["startup", "repair"])
def test_acceptance_calls_the_existing_installer_once(carrier_controller_binary, entry):
    result = _controller(carrier_controller_binary, entry + "-accept")
    assert result["install_calls"] == 1
    assert result["force_refresh_calls"] == 1


@pytest.mark.parametrize("entry", ["startup", "repair"])
@pytest.mark.parametrize("condition", ["matching", "unusable", "missing-carrier"])
def test_nonmismatch_has_no_publication(carrier_controller_binary, condition, entry):
    result = _controller(carrier_controller_binary, entry + "-" + condition + "-accept")
    assert result["alerts"] == []
    assert result["install_calls"] == 0


@pytest.mark.parametrize("condition", ["became-current", "became-unusable"])
def test_startup_revalidates_before_offering_the_carrier(
    carrier_controller_binary, condition
):
    result = _controller(carrier_controller_binary, "startup-" + condition + "-accept")
    assert result["force_refresh_calls"] == 1
    assert result["alerts"] == []
    assert result["install_calls"] == 0


def test_opening_over_an_older_runtime_asks_nothing_and_installs_nothing(
    carrier_controller_binary,
):
    result = _controller(carrier_controller_binary, "startup-outdated-accept")
    assert result["alerts"] == []
    assert result["install_calls"] == 0


def test_the_upgrade_card_is_the_confirmation(carrier_controller_binary):
    """The card names both versions, so a second dialog would ask twice."""
    result = _controller(carrier_controller_binary, "card-outdated")
    assert result["force_refresh_calls"] == 1
    assert result["alerts"] == []
    assert result["install_calls"] == 1


@pytest.mark.parametrize(
    "scenario",
    [
        "card-stale-outdated-cancel",  # another older generation is active now
        "card-cancel",  # the runtime is no longer outdated at all
        "menu-outdated-cancel",  # the menu names no installed generation
    ],
)
def test_consent_covers_only_the_generation_the_card_named(
    carrier_controller_binary, scenario
):
    result = _controller(carrier_controller_binary, scenario)
    assert len(result["alerts"]) == 1
    assert result["alerts"][0]["buttons"][0] == "Cancel"
    assert result["install_calls"] == 0


def test_a_verified_newer_carrier_keeps_the_upgrade_choice(policy_binary: Path) -> None:
    # The carrier relation, not a caller flag, decides the upgrade (contract I1).
    title, action, detail = _run(policy_binary, "reinstall-upgrade")
    assert title == "Upgrade to Vibecrafted 4.3.2?"
    assert action == "Upgrade to Vibecrafted 4.3.2"
    assert "Installed generation: 4.3.1+gaaaaaaaa" in detail


def test_same_generation_republish_requires_the_explicit_choice(
    policy_binary: Path,
) -> None:
    title, action, detail = _run(policy_binary, "reinstall-republish")
    assert title == "Republish the Vibecrafted runtime from this App?"
    assert action == "Republish anyway"
    assert "App carrier generation: 4.3.2+gaaaaaaaa" in detail
    assert "refuses to replace a newer runtime" in detail


def test_service_admission_failure_keeps_its_reason_and_installed_identity(
    policy_binary: Path,
) -> None:
    title, action, detail = _run(policy_binary, "reinstall-service")
    assert title == "Runtime service repair failed"
    assert action == "<none>"
    assert "Installed generation: 4.3.2+gaaaaaaaa" in detail
    assert "Service repair failed: receipt admission refused" in detail
    assert "may not resolve this failure" in detail
    assert "No runtime installation was found" not in detail
