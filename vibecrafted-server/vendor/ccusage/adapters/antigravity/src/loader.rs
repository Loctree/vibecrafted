use std::{collections::HashMap, path::PathBuf};

use crate::{
    LoadedEntry, PricingMap, Result, TimestampMs, TokenUsageRaw, cli::SharedArgs, parse_tz,
};

use super::{
    parser::{
        AntigravityDbState, AntigravityUsageEvent, DEFAULT_MODEL, calculate_antigravity_cost,
        event_to_loaded, merge_usage_event, missing_antigravity_pricing, parse_sqlite_file,
    },
    paths::conversation_db_paths,
};

#[derive(Debug, PartialEq)]
enum SkippedDatabase {
    Uninitialized(PathBuf),
    Unreadable { path: PathBuf, error: String },
}

/// Loads Antigravity generation metadata from all discovered conversation databases.
pub fn load_entries(shared: &SharedArgs, pricing: &PricingMap) -> Result<Vec<LoadedEntry>> {
    let (entries, warnings) = crate::progress::track_usage_load(
        crate::progress::UsageLoadAgent("Antigravity"),
        shared.json,
        || load_entries_with_warnings(shared, pricing),
    )?;
    warnings.iter().for_each(|warning| eprintln!("{warning}"));
    Ok(entries)
}

/// Loads Antigravity entries and returns the skipped-database messages instead
/// of printing them, so callers can emit them once their progress output stops.
pub fn load_entries_with_warnings(
    shared: &SharedArgs,
    pricing: &PricingMap,
) -> Result<(Vec<LoadedEntry>, Vec<String>)> {
    let (entries, skipped) = load_entries_inner(shared, pricing)?;
    let warnings = skipped
        .iter()
        .filter_map(|database| skipped_database_message(shared, database))
        .collect();
    Ok((entries, warnings))
}

fn skipped_database_message(shared: &SharedArgs, database: &SkippedDatabase) -> Option<String> {
    match database {
        SkippedDatabase::Uninitialized(path) => shared.debug.then(|| {
            format!(
                "Skipping uninitialized Antigravity database '{}': empty SQLite snapshot",
                path.display()
            )
        }),
        SkippedDatabase::Unreadable { path, error } => (crate::log_level() != Some(0)).then(|| {
            format!(
                "WARN  Skipping unreadable Antigravity database '{}': {error}",
                path.display()
            )
        }),
    }
}

fn load_entries_inner(
    shared: &SharedArgs,
    pricing: &PricingMap,
) -> Result<(Vec<LoadedEntry>, Vec<SkippedDatabase>)> {
    let (parsed_events, skipped) = conversation_db_paths()?.into_iter().fold(
        (Vec::new(), Vec::new()),
        |(mut events, mut skipped), database_path| {
            match parse_sqlite_file(&database_path) {
                Ok(Some(parsed)) => events.extend(parsed),
                Ok(None) => skipped.push(SkippedDatabase::Uninitialized(database_path)),
                Err(error) => skipped.push(SkippedDatabase::Unreadable {
                    path: database_path,
                    error: error.to_string(),
                }),
            }
            (events, skipped)
        },
    );
    let entries = finalize_events(parsed_events, shared, pricing);
    Ok((entries, skipped))
}

/// Deduplicates, sorts, and converts parsed Antigravity events into `LoadedEntry` rows.
pub fn finalize_events(
    events: Vec<AntigravityUsageEvent>,
    shared: &SharedArgs,
    pricing: &PricingMap,
) -> Vec<LoadedEntry> {
    let timezone = parse_tz(shared.timezone.as_deref());
    let mut events = deduplicate_events(events);
    events.sort_by_key(|event| event.timestamp);
    events
        .into_iter()
        .map(|event| event_to_loaded(event, timezone.as_ref(), shared.mode, pricing))
        .collect()
}

/// Deduplicate borrowed files without allocating a combined input vector.
pub fn finalize_event_slices(
    files: &[&Vec<AntigravityUsageEvent>],
    shared: &SharedArgs,
    pricing: &PricingMap,
) -> Vec<LoadedEntry> {
    let timezone = parse_tz(shared.timezone.as_deref());
    let mut events = deduplicate_events(files.iter().flat_map(|events| events.iter().cloned()));
    events.sort_by_key(|event| event.timestamp);
    events
        .into_iter()
        .map(|event| event_to_loaded(event, timezone.as_ref(), shared.mode, pricing))
        .collect()
}

fn deduplicate_events(
    events: impl IntoIterator<Item = AntigravityUsageEvent>,
) -> Vec<AntigravityUsageEvent> {
    deduplicate_with(events, |event| &event.identities, merge_usage_event)
}

fn deduplicate_with<T, K: Clone + Eq + std::hash::Hash>(
    events: impl IntoIterator<Item = T>,
    identities: impl Fn(&T) -> &[K],
    merge: impl Fn(&mut T, T),
) -> Vec<T> {
    let mut slots: Vec<Option<T>> = Vec::new();
    let mut identity_indexes = HashMap::new();
    for event in events {
        let mut matching_indexes = identities(&event)
            .iter()
            .filter_map(|identity| identity_indexes.get(identity).copied())
            .collect::<Vec<_>>();
        matching_indexes.sort_unstable();
        matching_indexes.dedup();
        let Some(target_index) = matching_indexes.first().copied() else {
            let target_index = slots.len();
            for identity in identities(&event) {
                identity_indexes.insert(identity.clone(), target_index);
            }
            slots.push(Some(event));
            continue;
        };

        for duplicate_index in matching_indexes.into_iter().skip(1) {
            if let Some(duplicate) = slots[duplicate_index].take() {
                merge(
                    slots[target_index]
                        .as_mut()
                        .expect("deduplication target must exist"),
                    duplicate,
                );
            }
        }
        merge(
            slots[target_index]
                .as_mut()
                .expect("deduplication target must exist"),
            event,
        );
        if let Some(target) = slots[target_index].as_ref() {
            for identity in identities(target) {
                identity_indexes.insert(identity.clone(), target_index);
            }
        }
    }
    slots.into_iter().flatten().collect()
}

fn original_events(
    mut event: AntigravityUsageEvent,
) -> impl Iterator<Item = AntigravityUsageEvent> {
    let originals = std::mem::take(&mut event.originals);
    originals
        .is_empty()
        .then_some(event)
        .into_iter()
        .chain(originals)
}

fn can_absorb_losslessly(target: &AntigravityUsageEvent, other: &AntigravityUsageEvent) -> bool {
    target.originals.is_empty()
        && other.originals.is_empty()
        && (target.from_generation, target.row_idx, target.sub_idx)
            <= (other.from_generation, other.row_idx, other.sub_idx)
        && target.session_id == other.session_id
        && (target.model != DEFAULT_MODEL || other.model == DEFAULT_MODEL)
        && (target.provider.is_some() || other.provider.is_none())
        && other.message_id_rank <= target.message_id_rank
        && other
            .identities
            .iter()
            .all(|identity| target.identities.contains(identity))
}

pub(super) fn deduplicate_ordered(
    events: impl IntoIterator<Item = AntigravityUsageEvent>,
) -> Vec<AntigravityUsageEvent> {
    let mut events: Vec<_> = events.into_iter().flat_map(original_events).collect();
    events.sort_by_key(|event| (event.from_generation, event.row_idx, event.sub_idx));
    // Keep replay inputs when a future step or bridge could change merge precedence.
    deduplicate_with(
        events,
        |event| &event.identities,
        |target, mut other| {
            if can_absorb_losslessly(target, &other) {
                merge_usage_event(target, other);
                return;
            }
            if target.originals.is_empty() {
                let first = target.clone();
                target.originals.push(first);
            }
            if other.originals.is_empty() {
                target.originals.push(other.clone());
            } else {
                target.originals.append(&mut other.originals);
            }
            merge_usage_event(target, other);
        },
    )
}

pub struct AntigravityProjectedEvent<'a> {
    pub session_id: &'a str,
    pub model: &'a str,
    pub timestamp: TimestampMs,
    pub input_tokens: u64,
    pub output_tokens: u64,
    pub cache_creation_tokens: u64,
    pub cache_read_tokens: u64,
    pub cost: f64,
    pub missing_pricing_model: Option<String>,
}

type EventOrder = (u32, bool, i64, u32);

struct CompactSlot {
    order: EventOrder,
    id_list_start: u32,
    id_list_len: u16,
    session: u32,
    model: u32,
    provider: Option<u64>,
    timestamp: TimestampMs,
    timestamp_rank: u8,
    input_tokens: u64,
    output_tokens: u64,
    cache_creation_tokens: u64,
    cache_read_tokens: u64,
    reasoning_tokens: u64,
    total_output_tokens: u64,
}

struct ReplayEvent {
    slot: CompactSlot,
    identity_ids: Vec<u32>,
}

impl ReplayEvent {
    fn merge(&mut self, other: Self, default_model: Option<u32>) {
        self.slot.merge(other.slot, default_model);
        for id in other.identity_ids {
            if !self.identity_ids.contains(&id) {
                self.identity_ids.push(id);
            }
        }
    }
}

impl CompactSlot {
    fn merge(&mut self, other: Self, default_model: Option<u32>) {
        if Some(self.model) == default_model {
            self.model = other.model;
        }
        if self.provider.is_none() {
            self.provider = other.provider;
        }
        if other.timestamp_rank > self.timestamp_rank
            || (other.timestamp_rank == self.timestamp_rank && other.timestamp < self.timestamp)
        {
            self.timestamp = other.timestamp;
            self.timestamp_rank = other.timestamp_rank;
        }
        self.input_tokens = self.input_tokens.max(other.input_tokens);
        self.output_tokens = self.output_tokens.max(other.output_tokens);
        self.cache_creation_tokens = self.cache_creation_tokens.max(other.cache_creation_tokens);
        self.cache_read_tokens = self.cache_read_tokens.max(other.cache_read_tokens);
        self.reasoning_tokens = self.reasoning_tokens.max(other.reasoning_tokens);
        self.total_output_tokens = self
            .total_output_tokens
            .max(other.total_output_tokens)
            .max(self.output_tokens.saturating_add(self.reasoning_tokens));
    }
}

#[derive(Default)]
pub struct AntigravityStreamReducer {
    sessions: Vec<String>,
    session_map: HashMap<String, u32>,
    models: Vec<String>,
    model_map: HashMap<String, u32>,
    slots: Vec<Option<CompactSlot>>,
    parents: Vec<u32>,
    id_arena: Vec<u8>,
    id_spans: Vec<(u32, u16)>,
    id_slots: Vec<u32>,
    id_hash_buckets: HashMap<u64, u32>,
    slot_id_lists: Vec<u32>,
    conflict_groups: HashMap<u32, Vec<ReplayEvent>>,
    oversized_ids: HashMap<String, u32>,
}

fn intern(value: String, strings: &mut Vec<String>, indexes: &mut HashMap<String, u32>) -> u32 {
    *indexes.entry(value).or_insert_with_key(|key| {
        let Ok(index) = u32::try_from(strings.len()) else {
            panic!("Antigravity string table overflow");
        };
        strings.push(key.clone());
        index
    })
}

impl AntigravityStreamReducer {
    pub fn new() -> Self {
        Self::default()
    }

    fn oversized_id(&mut self, identity: String, proposed: u32) -> u32 {
        *self.oversized_ids.entry(identity).or_insert_with(|| {
            let id = self.id_slots.len() as u32;
            self.id_slots.push(proposed);
            self.id_spans.push((0, 0));
            id
        })
    }

    fn identity_id(&mut self, identity: String, proposed: u32) -> u32 {
        let Ok(len) = u16::try_from(identity.len()) else {
            return self.oversized_id(identity, proposed);
        };
        let bytes = identity.as_bytes();
        let mut hash = bytes.iter().fold(0xcbf29ce484222325_u64, |h, byte| {
            (h ^ u64::from(*byte)).wrapping_mul(0x100000001b3)
        });
        // Probe on hash collisions, comparing bytes without a Vec per unique key.
        while let Some(&id) = self.id_hash_buckets.get(&hash) {
            let (start, size) = self.id_spans[id as usize];
            let start = start as usize;
            if &self.id_arena[start..start + usize::from(size)] == bytes {
                return id;
            }
            hash = hash.wrapping_add(1);
        }
        let Ok(offset) = u32::try_from(self.id_arena.len()) else {
            return self.oversized_id(identity, proposed);
        };
        let id = self.id_slots.len() as u32;
        self.id_hash_buckets.insert(hash, id);
        self.id_spans.push((offset, len));
        self.id_arena.extend_from_slice(bytes);
        self.id_slots.push(proposed);
        id
    }

    // Identities can still point at an absorbed slot after a transitive merge.
    fn root(&mut self, mut slot: u32) -> u32 {
        while self.parents[slot as usize] != slot {
            let parent = self.parents[slot as usize];
            let root = self.parents[parent as usize];
            self.parents[slot as usize] = root;
            slot = root;
        }
        slot
    }

    fn take_group(&mut self, root: u32) -> Vec<ReplayEvent> {
        if let Some(group) = self.conflict_groups.remove(&root) {
            return group;
        }
        let slot = self.slots[root as usize].take().expect("singleton root");
        let start = slot.id_list_start as usize;
        let end = start + usize::from(slot.id_list_len);
        vec![ReplayEvent {
            slot,
            identity_ids: self.slot_id_lists[start..end].to_vec(),
        }]
    }

    pub fn push_db_state(&mut self, file_order: u32, state: AntigravityDbState) {
        let events = state.sealed_events.into_iter().chain(state.tail_events);
        for event in events.flat_map(original_events) {
            let slot = CompactSlot {
                order: (
                    file_order,
                    event.from_generation,
                    event.row_idx,
                    event.sub_idx,
                ),
                id_list_start: self.slot_id_lists.len() as u32,
                id_list_len: event.identities.len() as u16,
                session: intern(event.session_id, &mut self.sessions, &mut self.session_map),
                model: intern(event.model, &mut self.models, &mut self.model_map),
                provider: event.provider,
                timestamp: event.timestamp,
                timestamp_rank: event.timestamp_rank,
                input_tokens: event.input_tokens,
                output_tokens: event.output_tokens,
                cache_creation_tokens: event.cache_creation_tokens,
                cache_read_tokens: event.cache_read_tokens,
                reasoning_tokens: event.reasoning_tokens,
                total_output_tokens: event.total_output_tokens,
            };
            let proposed = self.slots.len() as u32;
            let mut target = None;
            for identity in event.identities {
                let id = self.identity_id(identity, proposed);
                self.slot_id_lists.push(id);
                let found = self.id_slots[id as usize];
                if found == proposed {
                    continue;
                }
                let root = self.root(found);
                let Some(survivor) = target else {
                    target = Some(root);
                    continue;
                };
                if root != survivor {
                    let mut group = self.take_group(survivor);
                    group.extend(self.take_group(root));
                    self.parents[root as usize] = survivor;
                    self.conflict_groups.insert(survivor, group);
                }
            }
            let Some(root) = target else {
                self.parents.push(proposed);
                self.slots.push(Some(slot));
                continue;
            };
            // New identities may have appeared before the first matching one.
            let identity_ids = self.slot_id_lists.split_off(slot.id_list_start as usize);
            for &id in &identity_ids {
                self.id_slots[id as usize] = root;
            }
            let mut group = self.take_group(root);
            group.push(ReplayEvent { slot, identity_ids });
            self.conflict_groups.insert(root, group);
        }
    }

    pub fn finish_for_each(
        self,
        shared: &SharedArgs,
        pricing: &PricingMap,
        mut visit: impl FnMut(AntigravityProjectedEvent<'_>),
    ) {
        let default_model = self.model_map.get(DEFAULT_MODEL).copied();
        let Self {
            slots,
            sessions,
            models,
            conflict_groups,
            ..
        } = self;
        drop(self.id_hash_buckets);
        drop(self.id_arena);
        drop(self.id_slots);
        drop(self.id_spans);
        drop(self.parents);
        drop(self.oversized_ids);
        drop(self.slot_id_lists);
        drop(self.model_map);
        drop(self.session_map);
        // Promoted roots were taken out of slots. Independent components
        // commute, but bridges inside one component must replay in source order.
        let mut slots: Vec<_> = slots.into_iter().flatten().collect();
        for mut group in conflict_groups.into_values() {
            group.sort_by_key(|event| event.slot.order);
            let merged = deduplicate_with(
                group,
                |event| &event.identity_ids,
                |target, other| target.merge(other, default_model),
            );
            slots.extend(merged.into_iter().map(|event| event.slot));
        }
        slots.sort_unstable_by_key(|slot| (slot.timestamp, slot.order));
        for slot in slots {
            let model = models[slot.model as usize].as_str();
            let usage = TokenUsageRaw {
                input_tokens: slot.input_tokens,
                output_tokens: slot.total_output_tokens,
                cache_creation_input_tokens: slot.cache_creation_tokens,
                cache_read_input_tokens: slot.cache_read_tokens,
                speed: None,
                cache_creation: None,
            };
            visit(AntigravityProjectedEvent {
                session_id: &sessions[slot.session as usize],
                model,
                timestamp: slot.timestamp,
                input_tokens: slot.input_tokens,
                output_tokens: slot.output_tokens,
                cache_creation_tokens: slot.cache_creation_tokens,
                cache_read_tokens: slot.cache_read_tokens,
                cost: calculate_antigravity_cost(
                    model,
                    slot.provider,
                    usage,
                    slot.timestamp,
                    shared.mode,
                    pricing,
                ),
                missing_pricing_model: missing_antigravity_pricing(
                    model,
                    slot.provider,
                    usage,
                    shared.mode,
                    pricing,
                ),
            });
        }
    }
}

#[cfg(test)]
mod tests {
    use std::ffi::OsString;

    use ccusage_test_support::{EnvVarsGuard, Fixture};
    use serde_json::json;

    use super::*;
    use crate::parser::test_support::{
        UsageFixture, create_database, metadata_blob, step_metadata_blob, trajectory_metadata_blob,
    };

    fn shared(single_thread: bool) -> SharedArgs {
        SharedArgs {
            mode: crate::cli::CostMode::Calculate,
            single_thread,
            timezone: Some("UTC".to_string()),
            ..SharedArgs::default()
        }
    }

    fn load_single_unreadable_database() -> (PathBuf, String) {
        let (entries, skipped) =
            load_entries_inner(&shared(true), &PricingMap::load_embedded()).unwrap();
        assert!(entries.is_empty());
        match <[SkippedDatabase; 1]>::try_from(skipped) {
            Ok([SkippedDatabase::Unreadable { path, error }]) => (path, error),
            other => panic!("expected one unreadable database, got {other:?}"),
        }
    }

    fn load_from_fixture(fixture: &Fixture, single_thread: bool) -> Vec<LoadedEntry> {
        let pricing = PricingMap::load_embedded();
        load_from_fixture_with_pricing(fixture, single_thread, &pricing)
    }

    fn load_from_fixture_with_pricing(
        fixture: &Fixture,
        single_thread: bool,
        pricing: &PricingMap,
    ) -> Vec<LoadedEntry> {
        let _guard = EnvVarsGuard::set_many([(
            super::super::paths::ANTIGRAVITY_DATA_DIR_ENV,
            Some(OsString::from(fixture.root())),
        )]);
        load_entries(&shared(single_thread), pricing).unwrap()
    }

    fn snapshot_pricing() -> PricingMap {
        let mut pricing = PricingMap::default();
        assert_eq!(
            pricing.load_json(
                r#"{
                    "gemini-3-pro": {
                        "input_cost_per_token": 0.000001,
                        "output_cost_per_token": 0.000002,
                        "cache_creation_input_token_cost": 0.000001,
                        "cache_read_input_token_cost": 0.0000001
                    },
                    "gemini-3.6-flash": {
                        "input_cost_per_token": 0.000003,
                        "output_cost_per_token": 0.000004
                    },
                    "claude-opus-5-5": {
                        "input_cost_per_token": 0.000005,
                        "output_cost_per_token": 0.000025
                    }
                }"#
            ),
            3
        );
        pricing
    }

    #[test]
    fn loads_real_schema_rows_with_continuations_and_token_buckets() {
        let fixture = Fixture::new();
        let db_path = fixture.path("conversations/session.db");
        let first_usage = UsageFixture {
            input_tokens: 400,
            total_output_tokens: 200,
            cache_creation_tokens: 30,
            cache_read_tokens: 500,
            reasoning_tokens: 50,
            visible_output_tokens: 150,
            message_id: Some("message-1"),
            response_id: Some("response-1"),
            provider_assigned_message_id: Some("provider-1"),
            ..UsageFixture::default()
        };
        let continuation_usage = UsageFixture {
            input_tokens: 300,
            total_output_tokens: 100,
            reasoning_tokens: 25,
            visible_output_tokens: 75,
            message_id: Some("message-2"),
            response_id: Some("response-2"),
            ..UsageFixture::default()
        };
        create_database(
            &db_path,
            &[
                (
                    2,
                    metadata_blob(
                        None,
                        Some(continuation_usage),
                        Some((1_778_000_001, 0)),
                        &[],
                    ),
                ),
                (
                    1,
                    metadata_blob(
                        Some("Gemini 3 Pro"),
                        Some(first_usage),
                        Some((1_778_000_000, 123_000_000)),
                        &[],
                    ),
                ),
            ],
            &[],
            &[],
        );

        let entries = load_from_fixture(&fixture, true);

        assert_eq!(entries.len(), 2);
        assert_eq!(entries[0].model.as_deref(), Some("gemini-3-pro"));
        assert_eq!(entries[1].model.as_deref(), Some("gemini-3-pro"));
        assert_eq!(entries[0].data.message.id.as_deref(), Some("response-1"));
        assert_eq!(entries[0].data.message.usage.input_tokens, 400);
        assert_eq!(
            entries[0].data.message.usage.cache_creation_input_tokens,
            30
        );
        assert_eq!(entries[0].data.message.usage.cache_read_input_tokens, 500);
        assert_eq!(entries[0].data.message.usage.output_tokens, 150);
        assert_eq!(entries[0].extra_total_tokens, 50);
        assert_eq!(entries[1].data.message.usage.input_tokens, 300);
        assert_eq!(entries[1].data.message.usage.output_tokens, 75);
        assert_eq!(entries[1].extra_total_tokens, 25);
        assert!(entries[0].cost > 0.0);
    }

    #[test]
    fn decodes_model_id_without_counting_it_as_input_tokens() {
        let fixture = Fixture::new();
        create_database(
            &fixture.path("conversations/model-id.db"),
            &[(
                1,
                metadata_blob(
                    None,
                    Some(UsageFixture {
                        model_id: Some(246),
                        input_tokens: 4,
                        total_output_tokens: 6,
                        visible_output_tokens: 6,
                        response_id: Some("model-id-response"),
                        ..UsageFixture::default()
                    }),
                    Some((1_778_000_000, 0)),
                    &[],
                ),
            )],
            &[],
            &[],
        );

        let entries = load_from_fixture(&fixture, true);

        assert_eq!(entries.len(), 1);
        assert_eq!(entries[0].model.as_deref(), Some("gemini-2.5-pro"));
        assert_eq!(entries[0].data.message.usage.input_tokens, 4);
    }

    #[test]
    fn loads_multiple_databases_consistently() {
        let fixture = Fixture::new();
        create_database(
            &fixture.path("one/conversations/one.db"),
            &[(
                1,
                metadata_blob(
                    Some("gemini-3-pro"),
                    Some(UsageFixture {
                        input_tokens: 20,
                        total_output_tokens: 45,
                        visible_output_tokens: 40,
                        reasoning_tokens: 5,
                        response_id: Some("one"),
                        ..UsageFixture::default()
                    }),
                    Some((1_778_000_000, 0)),
                    &[],
                ),
            )],
            &[],
            &[],
        );
        create_database(
            &fixture.path("two/conversations/two.db"),
            &[(
                1,
                metadata_blob(
                    Some("gemini-3-pro"),
                    Some(UsageFixture {
                        input_tokens: 21,
                        total_output_tokens: 47,
                        visible_output_tokens: 41,
                        reasoning_tokens: 6,
                        response_id: Some("two"),
                        ..UsageFixture::default()
                    }),
                    Some((1_778_000_002, 0)),
                    &[],
                ),
            )],
            &[],
            &[],
        );
        let override_value = format!(
            "{},{}",
            fixture.path("one").display(),
            fixture.path("two").display()
        );
        let _guard = EnvVarsGuard::set_many([(
            super::super::paths::ANTIGRAVITY_DATA_DIR_ENV,
            Some(OsString::from(override_value)),
        )]);

        let single_threaded = load_entries(&shared(true), &PricingMap::load_embedded()).unwrap();
        let default_mode = load_entries(&shared(false), &PricingMap::load_embedded()).unwrap();

        assert_eq!(
            single_threaded
                .iter()
                .map(|entry| entry.data.message.id.clone())
                .collect::<Vec<_>>(),
            default_mode
                .iter()
                .map(|entry| entry.data.message.id.clone())
                .collect::<Vec<_>>()
        );
        assert_eq!(single_threaded.len(), 2);
    }

    #[test]
    fn deduplicates_response_ids_across_databases() {
        let fixture = Fixture::new();
        create_database(
            &fixture.path("first/conversations/first.db"),
            &[(
                1,
                metadata_blob(
                    Some("gemini-3-pro"),
                    Some(UsageFixture {
                        input_tokens: 20,
                        total_output_tokens: 40,
                        visible_output_tokens: 35,
                        reasoning_tokens: 5,
                        message_id: Some("shared-message"),
                        response_id: Some("shared-response"),
                        provider_assigned_message_id: Some("shared-provider"),
                        ..UsageFixture::default()
                    }),
                    Some((1_778_000_000, 0)),
                    &[],
                ),
            )],
            &[],
            &[],
        );
        create_database(
            &fixture.path("second/conversations/second.db"),
            &[(
                1,
                metadata_blob(
                    Some("gemini-3-pro"),
                    Some(UsageFixture {
                        input_tokens: 200,
                        total_output_tokens: 400,
                        visible_output_tokens: 350,
                        reasoning_tokens: 50,
                        message_id: Some("shared-message"),
                        response_id: Some("retry-response"),
                        provider_assigned_message_id: Some("shared-provider"),
                        ..UsageFixture::default()
                    }),
                    Some((1_778_000_001, 0)),
                    &[],
                ),
            )],
            &[],
            &[],
        );
        let override_value = format!(
            "{},{}",
            fixture.path("first").display(),
            fixture.path("second").display()
        );
        let _guard = EnvVarsGuard::set_many([(
            super::super::paths::ANTIGRAVITY_DATA_DIR_ENV,
            Some(OsString::from(override_value)),
        )]);

        let entries = load_entries(&shared(true), &PricingMap::load_embedded()).unwrap();

        assert_eq!(entries.len(), 1);
        assert_eq!(
            entries[0].data.message.id.as_deref(),
            Some("shared-response")
        );
        assert_eq!(entries[0].data.message.usage.input_tokens, 200);
        assert_eq!(entries[0].data.message.usage.output_tokens, 350);
    }

    #[test]
    fn collects_steps_and_retries_and_deduplicates_source_copies() {
        let fixture = Fixture::new();
        let shared_usage = UsageFixture {
            input_tokens: 100,
            total_output_tokens: 50,
            cache_creation_tokens: 5,
            cache_read_tokens: 7,
            reasoning_tokens: 10,
            visible_output_tokens: 40,
            message_id: Some("message-1"),
            response_id: Some("response-1"),
            provider_assigned_message_id: Some("provider-1"),
            ..UsageFixture::default()
        };
        let retry_usage = UsageFixture {
            input_tokens: 80,
            total_output_tokens: 30,
            reasoning_tokens: 5,
            visible_output_tokens: 25,
            message_id: Some("message-1"),
            response_id: Some("retry-response"),
            provider_assigned_message_id: Some("provider-1"),
            ..UsageFixture::default()
        };
        let step_retry_usage = UsageFixture {
            input_tokens: 11,
            total_output_tokens: 22,
            reasoning_tokens: 2,
            visible_output_tokens: 20,
            message_id: Some("step-retry-message"),
            response_id: Some("step-retry-response"),
            provider_assigned_message_id: Some("step-retry-provider"),
            ..UsageFixture::default()
        };
        create_database(
            &fixture.path("conversations/session.db"),
            &[(
                1,
                metadata_blob(
                    Some("gemini-3-pro"),
                    Some(shared_usage),
                    Some((1_778_100_001, 0)),
                    &[retry_usage],
                ),
            )],
            &[
                (
                    1,
                    step_metadata_blob(
                        None,
                        Some(shared_usage),
                        Some((1_778_100_000, 0)),
                        &[],
                        Some(7),
                    ),
                ),
                (
                    2,
                    step_metadata_blob(
                        Some("gemini-3-flash-agent"),
                        None,
                        Some((1_778_100_002, 0)),
                        &[step_retry_usage],
                        Some(7),
                    ),
                ),
            ],
            &[],
        );

        let entries = load_from_fixture(&fixture, true);

        assert_eq!(entries.len(), 2);
        assert_eq!(entries[0].data.message.usage.input_tokens, 100);
        assert_eq!(entries[0].data.message.usage.cache_creation_input_tokens, 5);
        assert_eq!(entries[0].data.message.usage.cache_read_input_tokens, 7);
        assert_eq!(entries[0].data.message.usage.output_tokens, 40);
        assert_eq!(entries[0].extra_total_tokens, 10);
        assert_eq!(entries[0].model.as_deref(), Some("gemini-3-pro"));
        assert_eq!(entries[1].model.as_deref(), Some("gemini-3.5-flash-high"));
        assert_eq!(entries[1].data.message.usage.input_tokens, 11);
    }

    #[test]
    fn attributes_step_and_retry_usage_to_their_token_models() {
        let fixture = Fixture::new();
        let step_usage = UsageFixture {
            model_id: Some(246),
            input_tokens: 10,
            total_output_tokens: 5,
            visible_output_tokens: 5,
            response_id: Some("step-pro"),
            ..UsageFixture::default()
        };
        let retry_usage = UsageFixture {
            model_id: Some(290),
            input_tokens: 20,
            total_output_tokens: 4,
            visible_output_tokens: 4,
            response_id: Some("retry-opus"),
            ..UsageFixture::default()
        };
        create_database(
            &fixture.path("conversations/session.db"),
            &[(1, metadata_blob(Some("gemini-2.5-flash"), None, None, &[]))],
            &[(
                1,
                step_metadata_blob(
                    None,
                    Some(step_usage),
                    Some((1_778_400_000, 0)),
                    &[retry_usage],
                    None,
                ),
            )],
            &[],
        );

        let _guard = EnvVarsGuard::set_many([(
            super::super::paths::ANTIGRAVITY_DATA_DIR_ENV,
            Some(OsString::from(fixture.root())),
        )]);
        let pricing = PricingMap::load_embedded();
        let entries = load_entries(&shared(true), &pricing).unwrap();

        assert_eq!(entries.len(), 2);
        let step = entries
            .iter()
            .find(|entry| entry.data.message.id.as_deref() == Some("step-pro"))
            .unwrap();
        let retry = entries
            .iter()
            .find(|entry| entry.data.message.id.as_deref() == Some("retry-opus"))
            .unwrap();
        assert_eq!(step.model.as_deref(), Some("gemini-2.5-pro"));
        assert_eq!(retry.model.as_deref(), Some("claude-4-opus"));
        let step_pricing = pricing.find("gemini-2.5-pro").unwrap();
        let retry_pricing = pricing.find("claude-4-opus").unwrap();
        let expected_step_cost = 10.0 * step_pricing.input + 5.0 * step_pricing.output;
        let expected_retry_cost = 20.0 * retry_pricing.input + 4.0 * retry_pricing.output;
        assert!((step.cost - expected_step_cost).abs() < 1e-15);
        assert!((retry.cost - expected_retry_cost).abs() < 1e-15);
        assert!(step.missing_pricing_model.is_none());
        assert!(retry.missing_pricing_model.is_none());
    }

    #[test]
    fn maps_required_aliases_and_keeps_unprovided_models_unprefixed() {
        let fixture = Fixture::new();
        let aliases = [
            "gemini-3-flash-agent",
            "gemini-3-flash-a",
            "gemini-3-flash-b",
            "gemini-3.6-flash",
            "gemini-unpriced-model",
        ];
        let rows = aliases
            .iter()
            .enumerate()
            .map(|(index, model)| {
                (
                    index as i64,
                    metadata_blob(
                        Some(model),
                        Some(UsageFixture {
                            input_tokens: 1,
                            total_output_tokens: 1,
                            visible_output_tokens: 1,
                            response_id: Some(match index {
                                0 => "alias-0",
                                1 => "alias-1",
                                2 => "alias-2",
                                3 => "alias-3",
                                _ => "alias-4",
                            }),
                            ..UsageFixture::default()
                        }),
                        Some((1_778_200_000 + index as u64, 0)),
                        &[],
                    ),
                )
            })
            .collect::<Vec<_>>();
        create_database(&fixture.path("conversations/session.db"), &rows, &[], &[]);

        let entries = load_from_fixture(&fixture, true);

        assert_eq!(
            entries
                .iter()
                .map(|entry| entry.model.as_deref())
                .collect::<Vec<_>>(),
            vec![
                Some("gemini-3.5-flash-high"),
                Some("gemini-3.5-flash-high"),
                Some("gemini-3.5-flash-high"),
                Some("gemini-3.6-flash"),
                Some("gemini-unpriced-model"),
            ]
        );
        assert!(entries.iter().all(|entry| {
            !entry
                .missing_pricing_model
                .as_deref()
                .unwrap_or_default()
                .starts_with("google/")
        }));
        assert!(entries[3].missing_pricing_model.is_none());
        assert_eq!(
            entries[4].missing_pricing_model.as_deref(),
            Some("gemini-unpriced-model")
        );
    }

    #[test]
    fn uses_trajectory_timestamp_when_generation_timestamp_is_missing() {
        let fixture = Fixture::new();
        create_database(
            &fixture.path("conversations/session.db"),
            &[(
                1,
                metadata_blob(
                    Some("gemini-3-pro"),
                    Some(UsageFixture {
                        input_tokens: 2,
                        total_output_tokens: 3,
                        visible_output_tokens: 3,
                        ..UsageFixture::default()
                    }),
                    None,
                    &[],
                ),
            )],
            &[],
            &[trajectory_metadata_blob(1_778_300_000, 456_000_000)],
        );

        let entries = load_from_fixture(&fixture, true);

        assert_eq!(entries.len(), 1);
        assert_eq!(entries[0].date, "2026-05-09");
        assert_eq!(entries[0].data.timestamp, "2026-05-09T04:13:20.456Z");
    }

    #[test]
    fn snapshots_production_reports_for_focused_periods() {
        let fixture = Fixture::new();
        create_database(
            &fixture.path("first/conversations/first.db"),
            &[(
                1,
                metadata_blob(
                    Some("gemini-3-pro"),
                    Some(UsageFixture {
                        input_tokens: 100,
                        total_output_tokens: 40,
                        visible_output_tokens: 30,
                        reasoning_tokens: 10,
                        cache_creation_tokens: 5,
                        cache_read_tokens: 20,
                        response_id: Some("snapshot-first"),
                        ..UsageFixture::default()
                    }),
                    Some((1_778_000_000, 0)),
                    &[],
                ),
            )],
            &[],
            &[],
        );
        create_database(
            &fixture.path("second/conversations/second.db"),
            &[(
                1,
                metadata_blob(
                    Some("gemini-3.6-flash"),
                    Some(UsageFixture {
                        input_tokens: 200,
                        total_output_tokens: 50,
                        visible_output_tokens: 50,
                        response_id: Some("snapshot-second"),
                        ..UsageFixture::default()
                    }),
                    Some((1_780_876_800, 0)),
                    &[],
                ),
            )],
            &[],
            &[],
        );
        create_database(
            &fixture.path("third/conversations/third.db"),
            &[
                (
                    1,
                    metadata_blob(
                        None,
                        Some(UsageFixture {
                            model_id: Some(1402),
                            input_tokens: 300,
                            total_output_tokens: 60,
                            visible_output_tokens: 60,
                            response_id: Some("snapshot-opus-id"),
                            ..UsageFixture::default()
                        }),
                        Some((1_781_481_600, 0)),
                        &[],
                    ),
                ),
                (
                    2,
                    metadata_blob(
                        Some("model_placeholder_m402"),
                        Some(UsageFixture {
                            input_tokens: 400,
                            total_output_tokens: 80,
                            visible_output_tokens: 80,
                            response_id: Some("snapshot-opus-placeholder"),
                            ..UsageFixture::default()
                        }),
                        Some((1_781_481_660, 0)),
                        &[],
                    ),
                ),
            ],
            &[],
            &[],
        );
        let pricing = snapshot_pricing();
        let entries = load_from_fixture_with_pricing(&fixture, true, &pricing);
        for response_id in ["snapshot-opus-id", "snapshot-opus-placeholder"] {
            let entry = entries
                .iter()
                .find(|entry| entry.data.message.id.as_deref() == Some(response_id))
                .unwrap();
            assert_eq!(entry.model.as_deref(), Some("claude-opus-5-5"));
            assert!(entry.cost > 0.0);
            assert!(entry.missing_pricing_model.is_none());
        }
        let periods = [
            crate::cli::AgentReportKind::Daily,
            crate::cli::AgentReportKind::Weekly,
            crate::cli::AgentReportKind::Monthly,
            crate::cli::AgentReportKind::Session,
        ];
        let reports = periods
            .into_iter()
            .map(|kind| {
                let rows = crate::report::summarize_entries(&entries, kind).unwrap();
                (
                    format!("{kind:?}").to_lowercase(),
                    json!({
                    "json": crate::report::report_from_rows(&rows, kind),
                    "table": rows.iter().map(|row| json!({
                        "firstColumn": ccusage_core::first_column(kind),
                        "period": ccusage_core::summary_period(row),
                            "models": row.models_used,
                            "input": row.input_tokens,
                            "output": row.output_tokens,
                            "cacheCreate": row.cache_creation_tokens,
                            "cacheRead": row.cache_read_tokens,
                            "total": row.total_tokens(),
                            "cost": row.total_cost,
                        })).collect::<Vec<_>>(),
                    }),
                )
            })
            .collect::<std::collections::BTreeMap<_, _>>();

        insta::assert_json_snapshot!(reports);
    }

    #[test]
    fn skips_zero_byte_databases_and_reports_valid_entries() {
        let fixture = Fixture::new();
        let _ = fixture.write_file("conversations/empty.db", "");
        create_database(
            &fixture.path("conversations/session.db"),
            &[(
                1,
                metadata_blob(
                    Some("gemini-3-pro"),
                    Some(UsageFixture {
                        input_tokens: 10,
                        total_output_tokens: 5,
                        visible_output_tokens: 5,
                        response_id: Some("valid-response"),
                        ..UsageFixture::default()
                    }),
                    Some((1_778_000_000, 0)),
                    &[],
                ),
            )],
            &[],
            &[],
        );

        let entries = load_from_fixture(&fixture, true);

        assert_eq!(entries.len(), 1);
        assert_eq!(
            entries[0].data.message.id.as_deref(),
            Some("valid-response")
        );
    }

    #[test]
    fn returns_empty_report_when_only_zero_byte_databases_exist() {
        let fixture = Fixture::new();
        let database = fixture.write_file("conversations/empty.db", "");

        assert!(parse_sqlite_file(&database).unwrap().is_none());

        let entries = load_from_fixture(&fixture, true);

        assert!(entries.is_empty());
    }

    #[test]
    fn returns_empty_report_for_fresh_install_without_conversations_directory() {
        let fixture = Fixture::new();
        let summaries_path = fixture.path(".gemini/antigravity-cli/conversation_summaries.db");
        let _ = fixture.create_dir_all(".gemini/antigravity-cli");
        let connection = sqlite::open(&summaries_path).unwrap();
        connection
            .execute("CREATE TABLE summaries (id INTEGER PRIMARY KEY)")
            .unwrap();
        let _guard = EnvVarsGuard::set_many([
            (super::super::paths::ANTIGRAVITY_DATA_DIR_ENV, None),
            ("HOME", Some(OsString::from(fixture.root()))),
            ("USERPROFILE", Some(OsString::from(fixture.root()))),
        ]);

        assert!(
            super::super::paths::conversation_db_paths()
                .unwrap()
                .is_empty()
        );

        let entries = load_entries(&shared(true), &PricingMap::load_embedded()).unwrap();

        assert!(entries.is_empty());
    }

    #[test]
    fn skips_malformed_database_alongside_empty_databases() {
        let fixture = Fixture::new();
        let _ = fixture.write_file("conversations/empty.db", "");
        create_database(
            &fixture.path("conversations/malformed.db"),
            &[(1, vec![0x0a, 0x01, 0x80])],
            &[],
            &[],
        );
        let _guard = EnvVarsGuard::set_many([(
            super::super::paths::ANTIGRAVITY_DATA_DIR_ENV,
            Some(OsString::from(fixture.root())),
        )]);

        let (entries, skipped) =
            load_entries_inner(&shared(true), &PricingMap::load_embedded()).unwrap();

        assert!(entries.is_empty());
        assert_eq!(skipped.len(), 2);
        assert!(skipped.contains(&SkippedDatabase::Uninitialized(
            fixture.path("conversations/empty.db")
        )));
        assert!(skipped.iter().any(|database| matches!(
            database,
            SkippedDatabase::Unreadable { path, error }
                if *path == fixture.path("conversations/malformed.db")
                    && error.contains("parse Antigravity metadata")
        )));
    }

    #[test]
    fn skips_database_open_and_query_errors() {
        let fixture = Fixture::new();
        let not_a_database = fixture.write_file("conversations/not-a-db.db", "not sqlite");
        let _guard = EnvVarsGuard::set_many([(
            super::super::paths::ANTIGRAVITY_DATA_DIR_ENV,
            Some(OsString::from(fixture.root())),
        )]);

        let (path, error) = load_single_unreadable_database();

        assert_eq!(path, not_a_database);
        assert_eq!(
            error,
            "Failed to inspect Antigravity database: file is not a database (code 26)"
        );
    }

    #[test]
    fn skips_database_missing_generation_table() {
        let fixture = Fixture::new();
        let db_path = fixture.path("conversations/missing-table.db");
        let _ = fixture.create_dir_all("conversations");
        let connection = sqlite::open(&db_path).unwrap();
        connection
            .execute("CREATE TABLE other (id INTEGER)")
            .unwrap();
        let _guard = EnvVarsGuard::set_many([(
            super::super::paths::ANTIGRAVITY_DATA_DIR_ENV,
            Some(OsString::from(fixture.root())),
        )]);

        let (path, error) = load_single_unreadable_database();

        assert_eq!(path, db_path);
        assert!(error.contains("gen_metadata"), "{error}");
    }

    #[test]
    fn skips_database_with_invalid_optional_table_schema() {
        let fixture = Fixture::new();
        let db_path = fixture.path("conversations/bad-steps.db");
        let _ = fixture.create_dir_all("conversations");
        let connection = sqlite::open(&db_path).unwrap();
        connection
            .execute("CREATE TABLE gen_metadata (idx INTEGER PRIMARY KEY, data BLOB NOT NULL)")
            .unwrap();
        connection
            .execute("CREATE TABLE steps (idx INTEGER PRIMARY KEY, wrong BLOB)")
            .unwrap();
        connection
            .execute("CREATE TABLE trajectory_metadata_blob (data BLOB)")
            .unwrap();
        let data = metadata_blob(
            Some("gemini-3-pro"),
            Some(UsageFixture {
                input_tokens: 1,
                total_output_tokens: 1,
                visible_output_tokens: 1,
                ..UsageFixture::default()
            }),
            Some((1_778_000_000, 0)),
            &[],
        );
        let mut statement = connection
            .prepare("INSERT INTO gen_metadata (idx, data) VALUES (?1, ?2)")
            .unwrap();
        statement.bind((1, 1_i64)).unwrap();
        statement.bind((2, data.as_slice())).unwrap();
        statement.next().unwrap();
        let _guard = EnvVarsGuard::set_many([(
            super::super::paths::ANTIGRAVITY_DATA_DIR_ENV,
            Some(OsString::from(fixture.root())),
        )]);

        let (path, error) = load_single_unreadable_database();

        assert_eq!(path, db_path);
        assert!(error.contains("steps"), "{error}");
    }

    #[test]
    fn skips_database_with_malformed_metadata() {
        let fixture = Fixture::new();
        create_database(
            &fixture.path("conversations/malformed.db"),
            &[(1, vec![0x0a, 0x01, 0x80])],
            &[],
            &[],
        );
        let _guard = EnvVarsGuard::set_many([(
            super::super::paths::ANTIGRAVITY_DATA_DIR_ENV,
            Some(OsString::from(fixture.root())),
        )]);

        let (path, error) = load_single_unreadable_database();

        assert_eq!(path, fixture.path("conversations/malformed.db"));
        assert!(
            error.starts_with("Failed to parse Antigravity metadata row 1:"),
            "{error}"
        );
    }

    #[test]
    fn skipped_database_messages_name_the_path_once_and_respect_log_level() {
        let path = PathBuf::from("/data/conversations/broken.db");
        let unreadable = SkippedDatabase::Unreadable {
            path: path.clone(),
            error: "Failed to inspect Antigravity database: disk I/O error (code 10)".to_string(),
        };
        let uninitialized = SkippedDatabase::Uninitialized(path);
        let debug = SharedArgs {
            debug: true,
            ..shared(true)
        };

        {
            let _guard = EnvVarsGuard::set_many([("LOG_LEVEL", None::<OsString>)]);
            assert_eq!(
                skipped_database_message(&shared(true), &unreadable).as_deref(),
                Some(
                    "WARN  Skipping unreadable Antigravity database '/data/conversations/broken.db': Failed to inspect Antigravity database: disk I/O error (code 10)"
                )
            );
            assert_eq!(
                skipped_database_message(&shared(true), &uninitialized),
                None
            );
            assert!(skipped_database_message(&debug, &uninitialized).is_some());
        }

        let _guard = EnvVarsGuard::set_many([("LOG_LEVEL", Some(OsString::from("0")))]);
        assert_eq!(skipped_database_message(&shared(true), &unreadable), None);
    }
}
