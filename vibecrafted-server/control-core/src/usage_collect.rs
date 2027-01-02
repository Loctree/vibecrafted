//! `vc-server`-owned collection of provider usage and quota observations.
//!
//! One owner, no resident children. A collection is a bounded one-shot. Python
//! (`fleet_engine`, the kimi harvest, the agy snapshot) still runs for every
//! provider: it writes `telemetry/<agent>/quota.json` and scans junie and omp.
//! The same flight also reads claude, codex, grok, kimi, copilot and agy in
//! process through the `ccusage` adapters (`usage_ccusage`). That measurement
//! replaces Python's row for those providers. A dead Python interpreter does
//! not discard a measurement the in-process adapters already made. No
//! per-provider monitor has to be alive for the numbers to move.
//!
//! Two modes, and only the second may touch the network:
//!
//! * `local` — scan host session stores; reads only files on this machine;
//! * `quota` — ask a provider-owned source for live windows or exhaustion status,
//!   strictly on explicit request or task preflight.
//!
//! Providers without a quota source report `unavailable` — never a guess.

use std::io::{Read, Write};
use std::path::PathBuf;
use std::process::Stdio;
use std::sync::Mutex;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use serde::{Deserialize, Serialize};
use serde_json::{Value, json};

use crate::ControlPlane;
use crate::usage::{USAGE_PROVIDER_ADAPTERS, telemetry_python};

const COLLECT_TIMEOUT: Duration = Duration::from_secs(90);
const QUOTA_TIMEOUT: Duration = Duration::from_secs(45);
const STAMP_FILE: &str = ".collect-local.json";

static SINGLE_FLIGHT: Mutex<()> = Mutex::new(());

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum CollectMode {
    Local,
    Quota,
}

impl CollectMode {
    fn name(self) -> &'static str {
        match self {
            Self::Local => "local",
            Self::Quota => "quota",
        }
    }
}

#[derive(Clone, Debug, Serialize, Deserialize, PartialEq, Eq)]
pub struct AgentCollect {
    pub agent: String,
    /// `ok`, `unavailable`, `error`, `timeout` or `skipped`.
    pub status: String,
    pub detail: String,
}

#[derive(Clone, Debug, Serialize, Deserialize, PartialEq, Eq)]
pub struct CollectOutcome {
    pub mode: String,
    pub started: bool,
    pub reason: String,
    pub agents: Vec<AgentCollect>,
}

impl CollectOutcome {
    fn skipped(mode: CollectMode, reason: &str) -> Self {
        Self {
            mode: mode.name().to_string(),
            started: false,
            reason: reason.to_string(),
            agents: Vec::new(),
        }
    }
}

const COLLECT_SCRIPT: &str = r#"
import contextlib, importlib.util, io, json, sys, time
from pathlib import Path

request = json.load(sys.stdin)
import vibecrafted_core

telemetry = Path(vibecrafted_core.__file__).resolve().parent / "runtime" / "telemetry"
sys.path.insert(0, str(telemetry))
import fleet_engine
import native_quota


def load(name, relative):
    spec = importlib.util.spec_from_file_location(name, telemetry / relative)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def collect_agy(quota):
    observation = native_quota.collect_agy_usage_cli() if quota else None
    root = fleet_engine.quota_dir("agy")
    path = root / "quota.json"
    with fleet_engine.publication_lease(root):
        snapshot = fleet_engine._load_json(path)
        if not observation or not observation.get("windows"):
            module = load("agy_monitor", "agy-monitor/agy_monitor.py")
            config = module.load_config(None)
            code = module.cmd_once(config)
            if code or not snapshot:
                return code
            # The dashboard prefers the fleet path over the monitor's own file.
            current = fleet_engine._load_json(module.quota_path(config))
            if not current:
                return 0
            observation = fleet_engine._retained_live_quota(snapshot, current)
            if not observation:
                fleet_engine.atomic_write_json(path, current)
                return 0
            snapshot = current
        windows = observation["windows"]
        metrics = snapshot.get("metrics")
        tokens = metrics.get("estimated_tokens") if isinstance(metrics, dict) else None
        observation["drain"] = native_quota.compute_drain_metrics(
            "agy", windows, tokens_recent_24h=fleet_engine._as_int(tokens)
        )
        exhausted = any(window["remaining_ratio"] <= 0.01 for window in windows)
        observation["status"] = "RESOURCE_EXHAUSTED" if exhausted else "OK"
        previous = snapshot.get("quota")
        snapshot["quota"] = {**previous, **observation} if isinstance(previous, dict) else observation
        snapshot["ts"] = int(time.time())
        fleet_engine.atomic_write_json(path, snapshot)
    return 0


results = []
quota = request["mode"] == "quota"
tokscale_agents = {"claude", "codex", "copilot", "grok"}
live = {}
if quota and tokscale_agents.intersection(request["agents"]):
    live = native_quota.collect_tokscale_usage_cli()
for agent in request["agents"]:
    row = {"agent": agent, "status": "ok", "detail": ""}
    sink = io.StringIO()
    try:
        with contextlib.redirect_stdout(sink):
            if agent == "kimi":
                module = load("kimi_monitor", "kimi-monitor/kimi_monitor.py")
                config = module.load_config(None)
                code = module.cmd_once(config) if quota else module.cmd_archive(config)
                if code:
                    row["status"], row["detail"] = "error", f"kimi exit {code}"
            elif agent == "agy":
                if collect_agy(quota):
                    row["status"] = "error" if quota else "unavailable"
                    row["detail"] = "no active agy session"
            elif agent in fleet_engine.FLEET_AGENTS:
                if quota and agent in tokscale_agents and agent in live:
                    fleet_engine.publish_live_quota_observation(
                        agent, live[agent], fleet_engine.quota_dir(agent)
                    )
                elif quota:
                    native = getattr(fleet_engine, "refresh_native_quota", None)
                    found = bool(
                        native
                        and native(
                            agent,
                            fleet_engine.default_store(agent),
                            fleet_engine.quota_dir(agent),
                        )
                    )
                    if not found:
                        row["status"] = "unavailable"
                        row["detail"] = "no native quota-window observation available"
                else:
                    code = fleet_engine.run(
                        agent,
                        "once",
                        fleet_engine.default_store(agent),
                        fleet_engine.quota_dir(agent),
                    )
                    if code:
                        row["status"], row["detail"] = "error", f"engine exit {code}"
            else:
                row["status"], row["detail"] = "unavailable", "unknown provider"
    except Exception as exc:  # noqa: BLE001 - one provider must not hide the rest
        busy = getattr(fleet_engine, "TelemetryBusy", None)
        if busy and isinstance(exc, busy):
            row["status"], row["detail"] = "skipped", "another collector owns this provider projection"
        else:
            row["status"], row["detail"] = "error", f"{type(exc).__name__}: {exc}"[:200]
    results.append(row)
json.dump(results, sys.stdout)
"#;

impl ControlPlane {
    fn collect_stamp_path(&self) -> PathBuf {
        self.home().join("telemetry").join(STAMP_FILE)
    }

    fn collected_age(&self) -> Option<Duration> {
        let raw = std::fs::read(self.collect_stamp_path()).ok()?;
        let at = serde_json::from_slice::<Value>(&raw)
            .ok()?
            .get("at")?
            .as_u64()?;
        let now = SystemTime::now().duration_since(UNIX_EPOCH).ok()?.as_secs();
        Some(Duration::from_secs(now.saturating_sub(at)))
    }

    /// Refresh the local projections of all supported providers, unless a
    /// collection newer than `min_interval` already exists or one is running.
    #[must_use]
    pub fn collect_local_usage(&self, min_interval: Duration) -> CollectOutcome {
        if self.collected_age().is_some_and(|age| age < min_interval) {
            return CollectOutcome::skipped(CollectMode::Local, "recent collection exists");
        }
        let agents = USAGE_PROVIDER_ADAPTERS
            .iter()
            .map(|agent| (*agent).to_string())
            .collect::<Vec<_>>();
        let outcome = self.run_collect(CollectMode::Local, &agents, COLLECT_TIMEOUT);
        if outcome.started {
            let now = SystemTime::now()
                .duration_since(UNIX_EPOCH)
                .map_or(0, |elapsed| elapsed.as_secs());
            let path = self.collect_stamp_path();
            if let Some(parent) = path.parent() {
                let _ = std::fs::create_dir_all(parent);
            }
            let _ = std::fs::write(path, json!({"at": now}).to_string());
        }
        outcome
    }

    /// Ask provider-owned sources about quota for exactly `agents`. This is the
    /// only call that may reach the network, and only for providers that have
    /// such a source; the caller is an explicit request or a task preflight.
    #[must_use]
    pub fn refresh_quota(&self, agents: &[String]) -> CollectOutcome {
        let wanted = agents
            .iter()
            .filter(|agent| USAGE_PROVIDER_ADAPTERS.contains(&agent.as_str()))
            .cloned()
            .collect::<Vec<_>>();
        if wanted.is_empty() {
            return CollectOutcome::skipped(CollectMode::Quota, "no supported provider requested");
        }
        self.run_collect(CollectMode::Quota, &wanted, QUOTA_TIMEOUT)
    }

    fn run_collect(
        &self,
        mode: CollectMode,
        agents: &[String],
        timeout: Duration,
    ) -> CollectOutcome {
        let Ok(_flight) = SINGLE_FLIGHT.try_lock() else {
            return CollectOutcome::skipped(mode, "a collection is already running");
        };
        let python = self.invoke_python(mode, agents, timeout);
        if mode != CollectMode::Local {
            return python;
        }
        let measured = crate::usage_ccusage::collect(&self.home());
        let _ = crate::usage_tokscale::collect(&self.home());
        overlay_ccusage(agents, python, &measured)
    }

    fn invoke_python(
        &self,
        mode: CollectMode,
        agents: &[String],
        timeout: Duration,
    ) -> CollectOutcome {
        let Some(mut command) = telemetry_python() else {
            return CollectOutcome::skipped(mode, "no python interpreter");
        };
        command
            .arg("-c")
            .arg(COLLECT_SCRIPT)
            .env("VIBECRAFTED_HOME", self.home())
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::null());
        let Ok(mut child) = command.spawn() else {
            return CollectOutcome::skipped(mode, "collector could not start");
        };
        if let Some(mut stdin) = child.stdin.take() {
            let payload = json!({"mode": mode.name(), "agents": agents}).to_string();
            let _ = stdin.write_all(payload.as_bytes());
        }
        let deadline = Instant::now() + timeout;
        let status = loop {
            match child.try_wait() {
                Ok(Some(status)) => break Some(status),
                Ok(None) if Instant::now() >= deadline => {
                    let _ = child.kill();
                    let _ = child.wait();
                    break None;
                }
                Ok(None) => std::thread::sleep(Duration::from_millis(50)),
                Err(_) => break None,
            }
        };
        let mut stdout = String::new();
        if let Some(mut pipe) = child.stdout.take() {
            let _ = pipe.read_to_string(&mut stdout);
        }
        let parsed = status
            .filter(|status| status.success())
            .and_then(|_| serde_json::from_str::<Vec<AgentCollect>>(&stdout).ok());
        match parsed {
            Some(agents) => CollectOutcome {
                mode: mode.name().to_string(),
                started: true,
                reason: String::new(),
                agents,
            },
            None => CollectOutcome {
                mode: mode.name().to_string(),
                started: true,
                reason: "collector failed or timed out".to_string(),
                agents: agents
                    .iter()
                    .map(|agent| AgentCollect {
                        agent: agent.clone(),
                        status: "timeout".to_string(),
                        detail: "collector did not finish".to_string(),
                    })
                    .collect(),
            },
        }
    }
}

fn overlay_ccusage(
    agents: &[String],
    python: CollectOutcome,
    measured: &[crate::usage_ccusage::ProviderRow],
) -> CollectOutcome {
    let fallback = if python.reason.is_empty() {
        "collector did not finish"
    } else {
        python.reason.as_str()
    };
    let python_rows = if python.agents.is_empty() {
        agents
            .iter()
            .map(|agent| AgentCollect {
                agent: agent.clone(),
                status: "error".to_string(),
                detail: fallback.to_string(),
            })
            .collect::<Vec<_>>()
    } else {
        python.agents
    };
    let rows = agents
        .iter()
        .map(|agent| {
            if let Some(row) = measured.iter().find(|row| row.agent == agent) {
                return AgentCollect {
                    agent: agent.clone(),
                    status: row.status.clone(),
                    detail: row.detail.clone(),
                };
            }
            python_rows
                .iter()
                .find(|row| row.agent == *agent)
                .cloned()
                .unwrap_or_else(|| AgentCollect {
                    agent: agent.clone(),
                    status: "error".to_string(),
                    detail: "collector did not finish".to_string(),
                })
        })
        .collect();
    CollectOutcome {
        mode: CollectMode::Local.name().to_string(),
        started: true,
        reason: String::new(),
        agents: rows,
    }
}
