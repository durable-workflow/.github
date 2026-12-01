//! Replay the shared replay-clock vectors through the installed Rust SDK.
//!
//! Reads the vectors JSON from the path in argv[1] and prints one JSON object
//! mapping each case id to its observations. Times are UTC RFC 3339 with six
//! fractional digits and Z; an unavailable read is null.
use std::sync::{Arc, Mutex};
use std::time::Duration;

use durable_workflow::testing::{WorkflowEnvironment, WorkflowHistory};
use durable_workflow::{
    ChildWorkflowOptions, Client, Error, ParallelOperation, Worker, WorkflowContext,
};
use serde_json::{json, Map, Value};

const GROUPED_CHILD_SCHEMA: &str = "durable-workflow.replay-clock-grouped-child-conformance/v1";
const MIXED_GROUP_SCHEMA: &str = "durable-workflow.replay-clock-mixed-group-conformance/v1";
const SELECTION_SCHEMA: &str = "durable-workflow.replay-clock-selection-conformance/v1";

/// Carriers the offline history builder refuses up front: another run's
/// carrier and a low-precision `started_at`. Every other carrier is accepted
/// by the builder; an unproved one (the redrive source on ordinary history)
/// is then left absent during replay.
const BUILDER_REFUSES: [&str; 2] = ["carrier-for-another-run", "carrier-low-precision"];

/// Only an unavailable clock is reported as null; any other error fails the run.
fn read(ctx: &WorkflowContext) -> Result<Value, Error> {
    match ctx.replay_now() {
        Ok(time) => Ok(json!(time.to_rfc3339_opts(chrono::SecondsFormat::Micros, true))),
        Err(Error::ReplayClockUnavailable) => Ok(Value::Null),
        Err(error) => Err(error),
    }
}

fn micros(text: &Value) -> Option<i64> {
    let parsed = chrono::DateTime::parse_from_rfc3339(text.as_str()?).ok()?;
    Some(parsed.timestamp_micros())
}

fn main() {
    let path = std::env::args().nth(1).expect("vectors path");
    let vectors: Value = serde_json::from_str(&std::fs::read_to_string(path).expect("vectors")).expect("json");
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
        let deadline = chrono::DateTime::parse_from_rfc3339(spec["deadline_at"].as_str().expect("deadline"))
            .expect("deadline timestamp").with_timezone(&chrono::Utc);
        worker.register_workflow(spec["type"].as_str().unwrap(), move |ctx: WorkflowContext, _args: Value| {
            let (activity, sink) = (activity.clone(), sink.clone());
            async move {
                let entry = read(&ctx)?;
                let mut repeated = read(&ctx)? == entry;
                ctx.activity(activity, json!([])).await?;
                let after_activity = ctx.replay_now()?;
                let mut current = after_activity;
                repeated &= ctx.replay_now()? == current;
                let mut timer_reads = Vec::new();
                while current < deadline {
                    ctx.sleep(Duration::from_secs(seconds)).await?;
                    let after_timer = ctx.replay_now()?;
                    assert!(after_timer > current, "the timer did not advance the replay clock");
                    current = after_timer;
                    repeated &= ctx.replay_now()? == current;
                    timer_reads.push(current.to_rfc3339_opts(chrono::SecondsFormat::Micros, true));
                }
                let observed = json!({"entry":entry,"repeated_reads_equal":repeated,
                    "after_activity":after_activity.to_rfc3339_opts(chrono::SecondsFormat::Micros, true),
                    "after_timer":current.to_rfc3339_opts(chrono::SecondsFormat::Micros, true),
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
        if schema != MIXED_GROUP_SCHEMA && schema != SELECTION_SCHEMA {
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
