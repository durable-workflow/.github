//! Replay the shared replay-clock vectors through the installed Rust SDK.
//!
//! Reads the vectors JSON from the path in argv[1] and prints one JSON object
//! mapping each case id to its observations. Times are UTC RFC 3339 with six
//! fractional digits and Z; an unavailable read is null.
use std::fmt::Debug;
use std::sync::{Arc, Mutex};
use std::time::Duration;

use durable_workflow::testing::{WorkflowEnvironment, WorkflowHistory};
use durable_workflow::{
    ChildWorkflowOptions, Client, ConditionWaitOptions, ConditionWaitResult, Error, ParallelOperation, Worker,
    WorkflowContext,
};
use jiff::Timestamp;
use serde_json::{json, Map, Value};

mod condition_resolution;

const GROUPED_CHILD_SCHEMA: &str = "durable-workflow.replay-clock-grouped-child-conformance/v1";
const MIXED_GROUP_SCHEMA: &str = "durable-workflow.replay-clock-mixed-group-conformance/v1";
const SELECTION_SCHEMA: &str = "durable-workflow.replay-clock-selection-conformance/v1";
const CONDITION_SCHEMA: &str = "durable-workflow.replay-clock-condition-conformance/v1";
const SIGNAL_SCHEMA: &str = "durable-workflow.replay-clock-signal-conformance/v1";
const CONDITION_READS: [&str; 6] = ["after_selection", "after_satisfied", "after_native_timeout",
    "after_core_timeout", "after_late_timeout", "after_second_satisfied"];

/// Rust validates each authored wait's occurrence and predicate identity
/// exactly. The shared history carries neither, so this binding adds its own
/// authoring identity to every row of wait `condition-N` (call ordinal N-1).
fn with_condition_identity(vectors: &mut Value) {
    let identity = vectors["binding_identity"]["rust"].clone();
    let (Some(prefix), Some(fingerprint)) = (identity["occurrence_prefix"].as_str(), identity["condition_definition_fingerprint"].as_str()) else {
        return;
    };
    for event in vectors["history"].as_array_mut().unwrap() {
        let Some(wait) = event["payload"]["condition_wait_id"].as_str().map(str::to_owned) else { continue };
        let ordinal: u64 = wait.trim_start_matches("condition-").parse::<u64>().expect("condition ordinal") - 1;
        let payload = event["payload"].as_object_mut().unwrap();
        payload.insert("condition_wait_occurrence_id".into(), json!(format!("{prefix}{ordinal}")));
        if !event["event_type"].as_str().unwrap_or_default().starts_with("Timer") {
            event["payload"]["condition_definition_fingerprint"] = json!(fingerprint);
        }
    }
}

/// Carriers the offline history builder refuses up front: another run's
/// carrier and a low-precision `started_at`. Every other carrier is accepted
/// by the builder; an unproved one (the redrive source on ordinary history)
/// is then left absent during replay.
const BUILDER_REFUSES: [&str; 2] = ["carrier-for-another-run", "carrier-low-precision"];

// Both SDK timestamp types render RFC 3339 in UTC. Read that spelling
// so the fixture runs with the default features of either published SDK.
fn clock_value(time: impl Debug) -> Timestamp {
    format!("{time:?}").parse().expect("valid UTC clock observation")
}

/// Only an unavailable clock is reported as null; any other error fails the run.
fn read(ctx: &WorkflowContext) -> Result<Value, Error> {
    match ctx.replay_now() {
        Ok(time) => Ok(json!(format!("{:.6}", clock_value(time)))),
        Err(Error::ReplayClockUnavailable) => Ok(Value::Null),
        Err(error) => Err(error),
    }
}

fn micros(text: &Value) -> Option<i64> {
    let parsed = text.as_str()?.parse::<Timestamp>().ok()?;
    parsed.as_nanosecond().div_euclid(1_000).try_into().ok()
}

fn main() {
    let path = std::env::args().nth(1).expect("vectors path");
    let mut vectors: Value = serde_json::from_str(&std::fs::read_to_string(path).expect("vectors")).expect("json");
    if vectors["schema"] == condition_resolution::SCHEMA {
        let args: Vec<String> = std::env::args().collect();
        return condition_resolution::main(vectors, &args);
    }
    with_condition_identity(&mut vectors);
    let schema = vectors["schema"].as_str().unwrap_or_default().to_owned();
    let spec = vectors["workflow"].clone();
    let seen: Arc<Mutex<Option<Value>>> = Arc::new(Mutex::new(None));

    let mut worker = Worker::new(Client::new("http://127.0.0.1:9").expect("client"), "conformance");
    let sink = seen.clone();
    if schema == GROUPED_CHILD_SCHEMA {
        let child_type = spec["child_workflow_type"].as_str().unwrap().to_owned();
        worker.register_workflow(spec["type"].as_str().unwrap(), move |ctx: WorkflowContext, _args: Value| {
            let (child_type, sink) = (child_type.clone(), sink.clone());
            async move {
                let entry = read(&ctx)?;
                let repeated = read(&ctx)? == entry;
                ctx.parallel(vec![
                    ParallelOperation::child_workflow(child_type.clone(), ChildWorkflowOptions::new("conformance"), json!([0])),
                    ParallelOperation::child_workflow(child_type.clone(), ChildWorkflowOptions::new("conformance"), json!([1])),
                ])
                .await?;
                let after_distinct = read(&ctx)?;
                let repeated_distinct = read(&ctx)? == after_distinct;
                ctx.parallel(vec![
                    ParallelOperation::child_workflow(child_type.clone(), ChildWorkflowOptions::new("conformance"), json!([2])),
                    ParallelOperation::child_workflow(child_type, ChildWorkflowOptions::new("conformance"), json!([3])),
                ])
                .await?;
                let after_tie = read(&ctx)?;
                let repeated_tie = read(&ctx)? == after_tie;
                let observed = json!({
                    "entry": entry,
                    "repeated_reads_equal": repeated,
                    "after_distinct_group": after_distinct,
                    "repeated_after_distinct_equal": repeated_distinct,
                    "after_tie_group": after_tie,
                    "repeated_after_tie_equal": repeated_tie,
                });
                *sink.lock().unwrap() = Some(observed.clone());
                Ok(observed)
            }
        });
    } else if schema == SIGNAL_SCHEMA {
        let members: Vec<(String, String)> = spec["members"].as_array().unwrap().iter()
            .map(|member| (member["key"].as_str().unwrap().to_owned(), member["activity_type"].as_str().unwrap().to_owned()))
            .collect();
        let signal_name = spec["signal_name"].as_str().unwrap().to_owned();
        let waits = spec["waits"].as_u64().unwrap();
        worker.register_workflow(spec["type"].as_str().unwrap(), move |ctx: WorkflowContext, _args: Value| {
            let (members, signal_name, sink) = (members.clone(), signal_name.clone(), sink.clone());
            async move {
                let selection = ctx.select_keyed(members.into_iter()
                    .map(|(key, activity)| (key, ParallelOperation::activity(activity, json!([]))))
                    .collect()).await?;
                let mut reads = vec![read(&ctx)?];
                let mut signals = Vec::new();
                for _ in 0..waits {
                    signals.push(json!(ctx.wait_signal(signal_name.clone()).await?));
                    reads.push(read(&ctx)?);
                }
                let observed = json!({
                    "winner": selection.key,
                    "signals": signals,
                    "after_selection": reads[0],
                    "after_first_signal": reads[1],
                    "after_second_signal": reads[2],
                    "repeated_reads_equal": read(&ctx)? == reads[2],
                });
                *sink.lock().unwrap() = Some(observed.clone());
                Ok(observed)
            }
        });
    } else if schema == CONDITION_SCHEMA {
        let members: Vec<(String, String)> = spec["members"].as_array().unwrap().iter()
            .map(|member| (member["key"].as_str().unwrap().to_owned(), member["activity_type"].as_str().unwrap().to_owned()))
            .collect();
        let fingerprint = vectors["binding_identity"]["rust"]["condition_definition_fingerprint"].as_str().unwrap().to_owned();
        let waits: Vec<(String, Option<u64>)> = spec["waits"].as_array().unwrap().iter()
            .map(|wait| (wait["key"].as_str().unwrap().to_owned(), wait["timeout_seconds"].as_u64()))
            .collect();
        worker.register_workflow(spec["type"].as_str().unwrap(), move |ctx: WorkflowContext, _args: Value| {
            let (members, waits, fingerprint, sink) = (members.clone(), waits.clone(), fingerprint.clone(), sink.clone());
            async move {
                let selection = ctx.select_keyed(members.into_iter()
                    .map(|(key, activity)| (key, ParallelOperation::activity(activity, json!([]))))
                    .collect()).await?;
                let mut reads = vec![read(&ctx)?];
                let mut results = Vec::new();
                for (key, timeout) in waits {
                    let mut options = ConditionWaitOptions::new(key, fingerprint.clone());
                    if let Some(seconds) = timeout {
                        options = options.timeout(Duration::from_secs(seconds));
                    }
                    let result = ctx.wait_condition(options, || Ok(false)).await?;
                    results.push(result == ConditionWaitResult::Satisfied);
                    reads.push(read(&ctx)?);
                }
                let mut observed = json!({
                    "winner": selection.key,
                    "results": results,
                    "repeated_reads_equal": read(&ctx)? == *reads.last().unwrap(),
                });
                for (name, value) in CONDITION_READS.iter().zip(reads) {
                    observed[*name] = value;
                }
                *sink.lock().unwrap() = Some(observed.clone());
                Ok(observed)
            }
        });
    } else if schema == SELECTION_SCHEMA {
        let members: Vec<(String, String)> = spec["members"].as_array().unwrap().iter()
            .map(|member| (member["key"].as_str().unwrap().to_owned(), member["activity_type"].as_str().unwrap().to_owned()))
            .collect();
        worker.register_workflow(spec["type"].as_str().unwrap(), move |ctx: WorkflowContext, _args: Value| {
            let (members, sink) = (members.clone(), sink.clone());
            async move {
                let selection = ctx.select_keyed(members.into_iter()
                    .map(|(key, activity)| (key, ParallelOperation::activity(activity, json!([]))))
                    .collect()).await?;
                let after = read(&ctx)?;
                let observed = json!({
                    "winner": selection.key,
                    "time": after,
                    "unchanged_prefix": read(&ctx)? == after,
                });
                *sink.lock().unwrap() = Some(observed.clone());
                Ok(observed)
            }
        });
    } else if schema == MIXED_GROUP_SCHEMA {
        let activity = spec["activity_type"].as_str().unwrap().to_owned();
        let seconds = spec["timer_seconds"].as_u64().unwrap();
        worker.register_workflow(spec["type"].as_str().unwrap(), move |ctx: WorkflowContext, _args: Value| {
            let (activity, sink) = (activity.clone(), sink.clone());
            async move {
                let results = ctx.parallel(vec![
                    ParallelOperation::activity(activity, json!([])),
                    ParallelOperation::timer(Duration::from_secs(seconds)),
                ]).await?;
                let after = read(&ctx)?;
                let observed = json!({
                    "members": results.len(),
                    "time": after,
                    "unchanged_prefix": read(&ctx)? == after,
                });
                *sink.lock().unwrap() = Some(observed.clone());
                Ok(observed)
            }
        });
    } else {
        let (activity, seconds) = (spec["activity_type"].as_str().unwrap().to_owned(), spec["timer_seconds"].as_u64().unwrap());
        let deadline = spec["deadline_at"].as_str().expect("deadline")
            .parse::<Timestamp>().expect("deadline timestamp");
        worker.register_workflow(spec["type"].as_str().unwrap(), move |ctx: WorkflowContext, _args: Value| {
            let (activity, sink) = (activity.clone(), sink.clone());
            async move {
                let entry = read(&ctx)?;
                let mut repeated = read(&ctx)? == entry;
                ctx.activity(activity, json!([])).await?;
                let after_activity = clock_value(ctx.replay_now()?);
                let mut current = after_activity;
                repeated &= clock_value(ctx.replay_now()?) == current;
                let mut timer_reads = Vec::new();
                while current < deadline {
                    ctx.sleep(Duration::from_secs(seconds)).await?;
                    let after_timer = clock_value(ctx.replay_now()?);
                    assert!(after_timer > current, "the timer did not advance the replay clock");
                    current = after_timer;
                    repeated &= clock_value(ctx.replay_now()?) == current;
                    timer_reads.push(format!("{current:.6}"));
                }
                let observed = json!({"entry":entry,"repeated_reads_equal":repeated,
                    "after_activity":format!("{after_activity:.6}"),
                    "after_timer":format!("{current:.6}"),
                    "timer_reads":timer_reads});
                *sink.lock().unwrap() = Some(observed.clone());
                Ok(observed)
            }
        });
    }
    let environment = WorkflowEnvironment::from_worker(worker);

    let mut observations = Map::new();
    for case in vectors["cases"].as_array().unwrap() {
        let id = case["id"].as_str().unwrap();
        let history = WorkflowHistory::from_history(
            spec["type"].as_str().unwrap(),
            (),
            json!({"workflow_id":spec["workflow_id"],"run_id":spec["run_id"],"events":vectors["history"]}),
        )
        .expect("history");
        // The builder refuses only the other-run and low-precision carriers;
        // replay then runs without one, the same absence a worker applies.
        let history = match case.get("replay_clock") {
            Some(carrier) if BUILDER_REFUSES.contains(&id) => {
                let refused = history.clone().replay_clock(carrier.clone());
                assert!(refused.is_err(), "{id}: the builder accepted a carrier it must refuse");
                history
            }
            Some(carrier) => history
                .replay_clock(carrier.clone())
                .unwrap_or_else(|error| panic!("{id}: carrier refused: {error}")),
            None => history,
        };
        *seen.lock().unwrap() = None;
        let report = environment.replay(&history).unwrap_or_else(|error| panic!("{id}: {error}"));
        assert!(report.completed, "{id}: replay did not complete");
        let mut observed = seen.lock().unwrap().take().unwrap_or_else(|| panic!("{id}: no observation"));
        if schema != MIXED_GROUP_SCHEMA && schema != SELECTION_SCHEMA && schema != CONDITION_SCHEMA
            && schema != SIGNAL_SCHEMA
        {
            let (start_key, end_key) = if schema == GROUPED_CHILD_SCHEMA {
                ("after_distinct_group", "after_tie_group")
            } else {
                ("after_activity", "after_timer")
            };
            let elapsed = match (micros(&observed[start_key]), micros(&observed[end_key])) {
                (Some(start), Some(end)) => json!(end - start),
                _ => Value::Null,
            };
            observed["elapsed_microseconds"] = elapsed;
        }
        observations.insert(id.to_owned(), observed);
    }
    println!("{}", json!({"binding":"rust","sdk_version":std::env::var("DW_RUST_SDK_VERSION").unwrap_or_default(),
        "observations":observations}));
}
