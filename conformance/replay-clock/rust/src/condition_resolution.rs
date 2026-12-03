//! The condition wait resolution clock case (`--case condition-resolution`,
//! .github#525): recorded histories offline, and the live scenarios against
//! Native with a first execution, a cold replacement and an offline replay of
//! the export.
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;
use std::time::Duration;

use durable_workflow::testing::{WorkflowEnvironment, WorkflowHistory};
use durable_workflow::{
    ActivityOptions, Client, ConditionWaitOptions, ConditionWaitResult, Error, ParallelOperation,
    PayloadEnvelope, Worker, WorkflowContext, WorkflowResultOptions,
};
use serde_json::{json, Map, Value};

use crate::read;

pub const SCHEMA: &str = "durable-workflow.replay-clock-condition-resolution-conformance/v1";

/// What the workflows need from the vectors' `workflow` spec.
#[derive(Clone)]
struct Spec {
    activity: String,
    key: String,
    second_key: String,
    fired_key: String,
    approve: String,
    second_approve: String,
    noise: String,
    update: String,
    fingerprint: String,
    loser_seconds: u64,
    pass_seconds: u64,
    timed_seconds: u64,
    fired_seconds: u64,
    ordered_seconds: u64,
    types: Map<String, Value>,
}

impl Spec {
    fn new(vectors: &Value) -> Self {
        let spec = &vectors["workflow"];
        let text = |name: &str| spec[name].as_str().unwrap_or_else(|| panic!("workflow.{name}")).to_owned();
        let seconds = |name: &str| spec[name].as_u64().unwrap_or_else(|| panic!("workflow.{name}"));
        Spec {
            activity: text("activity_type"),
            key: text("condition_key"),
            second_key: text("second_condition_key"),
            fired_key: text("fired_condition_key"),
            approve: text("approve_signal"),
            second_approve: text("second_approve_signal"),
            noise: text("noise_signal"),
            update: text("update_name"),
            fingerprint: vectors["binding_identity"]["rust"]["condition_definition_fingerprint"]
                .as_str()
                .expect("binding_identity.rust.condition_definition_fingerprint")
                .to_owned(),
            loser_seconds: seconds("loser_timer_seconds"),
            pass_seconds: seconds("pass_timer_seconds"),
            timed_seconds: seconds("timed_wait_timeout_seconds"),
            fired_seconds: seconds("fired_wait_timeout_seconds"),
            ordered_seconds: seconds("ordered_timeout_seconds"),
            types: spec["types"].as_object().expect("workflow.types").clone(),
        }
    }

    fn type_of(&self, workflow: &str) -> String {
        self.types[workflow].as_str().expect("workflow type").to_owned()
    }

    fn options(&self, key: &str, timeout: Option<u64>) -> ConditionWaitOptions {
        let options = ConditionWaitOptions::new(key, self.fingerprint.clone());
        match timeout {
            Some(seconds) => options.timeout(Duration::from_secs(seconds)),
            None => options,
        }
    }
}

/// The activity queue is the workflow's single input.
fn queue_of(args: &Value) -> String {
    args.get(0).unwrap_or(args).as_str().expect("activity queue input").to_owned()
}

async fn echo(ctx: &WorkflowContext, spec: &Spec, queue: &str, value: Value) -> Result<Value, Error> {
    ctx.activity_with_options(spec.activity.clone(), ActivityOptions::new().task_queue(queue), json!([value]))
        .await
}

fn has_signal(ctx: &WorkflowContext, name: &str) -> Result<bool, Error> {
    Ok(!ctx.signals(name)?.is_empty())
}

/// Register every scenario workflow this binding authors on `worker`.
fn register(worker: &mut Worker, spec: &Spec) {
    // signal and timed-signal: anchor, one marked wait on the approve signal, echo.
    for (workflow, timed) in [("signal", false), ("timed-signal", true)] {
        let owned = spec.clone();
        let name = spec.type_of(workflow);
        worker.register_workflow(name.clone(), move |ctx: WorkflowContext, args: Value| {
            let spec = owned.clone();
            async move {
                let queue = queue_of(&args);
                echo(&ctx, &spec, &queue, json!("anchor")).await?;
                let before = read(&ctx)?;
                let reads = ctx.clone();
                let approve = spec.approve.clone();
                let result = ctx
                    .wait_condition(spec.options(&spec.key, timed.then_some(spec.timed_seconds)), move || {
                        has_signal(&reads, &approve)
                    })
                    .await?;
                let after = read(&ctx)?;
                let repeated = read(&ctx)? == after;
                let echoed = echo(&ctx, &spec, &queue, after.clone()).await?;
                Ok(json!({"before": before, "satisfied": result == ConditionWaitResult::Satisfied,
                    "after": after, "echoed": echoed, "repeated_reads_equal": repeated}))
            }
        });
        worker
            .declare_workflow_signals(&name, &[spec.approve.as_str(), spec.noise.as_str()])
            .expect("declare signals");
    }

    // fired-then-live: a wait whose timeout fires, then a live marked wait.
    {
        let owned = spec.clone();
        let name = spec.type_of("fired-then-live");
        worker.register_workflow(name.clone(), move |ctx: WorkflowContext, args: Value| {
            let spec = owned.clone();
            async move {
                let queue = queue_of(&args);
                echo(&ctx, &spec, &queue, json!("anchor")).await?;
                let before = read(&ctx)?;
                let fired = ctx
                    .wait_condition(spec.options(&spec.fired_key, Some(spec.fired_seconds)), || Ok(false))
                    .await?;
                let after_fired = read(&ctx)?;
                let reads = ctx.clone();
                let approve = spec.approve.clone();
                let result = ctx
                    .wait_condition(spec.options(&spec.key, None), move || has_signal(&reads, &approve))
                    .await?;
                let after = read(&ctx)?;
                let repeated = read(&ctx)? == after;
                let echoed = echo(&ctx, &spec, &queue, after.clone()).await?;
                Ok(json!({"before": before, "fired_satisfied": fired == ConditionWaitResult::Satisfied,
                    "after_fired": after_fired, "satisfied": result == ConditionWaitResult::Satisfied,
                    "after": after, "echoed": echoed, "repeated_reads_equal": repeated}))
            }
        });
        worker.declare_workflow_signals(&name, &[spec.approve.as_str()]).expect("declare signals");
    }

    // bare: after the wait only the selection's loser timer is awaited.
    {
        let owned = spec.clone();
        let name = spec.type_of("bare");
        worker.register_workflow(name.clone(), move |ctx: WorkflowContext, args: Value| {
            let spec = owned.clone();
            async move {
                let queue = queue_of(&args);
                let selection = ctx
                    .select_keyed(vec![
                        ("anchor", ParallelOperation::activity_with_options(
                            spec.activity.clone(), ActivityOptions::new().task_queue(queue.clone()), json!(["anchor"]))),
                        ("loser", ParallelOperation::timer(Duration::from_secs(spec.loser_seconds))),
                    ])
                    .await?;
                let before = read(&ctx)?;
                let reads = ctx.clone();
                let approve = spec.approve.clone();
                let result = ctx
                    .wait_condition(spec.options(&spec.key, None), move || has_signal(&reads, &approve))
                    .await?;
                let after = read(&ctx)?;
                let repeated = read(&ctx)? == after;
                let loser = selection.handles.iter().find(|handle| handle.index == 1).expect("loser handle");
                loser.await_result().await?;
                let echoed = echo(&ctx, &spec, &queue, after.clone()).await?;
                Ok(json!({"winner": selection.key, "before": before,
                    "satisfied": result == ConditionWaitResult::Satisfied, "after": after, "echoed": echoed,
                    "repeated_reads_equal": repeated}))
            }
        });
        worker.declare_workflow_signals(&name, &[spec.approve.as_str()]).expect("declare signals");
    }

    // ordered-update: a timed marked wait the approve update resolves.
    {
        let owned = spec.clone();
        let name = spec.type_of("ordered-update");
        worker.register_workflow(name.clone(), move |ctx: WorkflowContext, args: Value| {
            let spec = owned.clone();
            async move {
                let queue = queue_of(&args);
                echo(&ctx, &spec, &queue, json!("anchor")).await?;
                let before = read(&ctx)?;
                let reads = ctx.clone();
                let update = spec.update.clone();
                let result = ctx
                    .wait_condition(spec.options(&spec.key, Some(spec.ordered_seconds)), move || {
                        Ok(reads.updates(&update)?.iter().any(|arguments| arguments.first() == Some(&json!(true))))
                    })
                    .await?;
                let after = read(&ctx)?;
                let repeated = read(&ctx)? == after;
                let echoed = echo(&ctx, &spec, &queue, after.clone()).await?;
                Ok(json!({"before": before, "satisfied": result == ConditionWaitResult::Satisfied,
                    "after": after, "echoed": echoed, "repeated_reads_equal": repeated}))
            }
        });
        worker.register_update(name, spec.update.clone(), |_ctx, args: Value| async move {
            Ok(args.get(0).cloned().unwrap_or(args))
        });
    }

    // timer-pass: a concurrent branch's timer makes the predicate true. The
    // approve signal arrives late and is not part of the predicate.
    {
        let owned = spec.clone();
        let name = spec.type_of("timer-pass");
        worker.register_workflow(name.clone(), move |ctx: WorkflowContext, args: Value| {
            let spec = owned.clone();
            async move {
                let queue = queue_of(&args);
                echo(&ctx, &spec, &queue, json!("anchor")).await?;
                let before = read(&ctx)?;
                let flag = Arc::new(AtomicBool::new(false));
                let (set, seen) = (flag.clone(), flag);
                let pass = {
                    let ctx = ctx.clone();
                    let seconds = spec.pass_seconds;
                    async move {
                        ctx.sleep(Duration::from_secs(seconds)).await?;
                        set.store(true, Ordering::SeqCst);
                        Ok::<(), Error>(())
                    }
                };
                let wait = {
                    let ctx = ctx.clone();
                    let spec = spec.clone();
                    async move {
                        let result = ctx
                            .wait_condition(spec.options(&spec.key, None), move || Ok(seen.load(Ordering::SeqCst)))
                            .await?;
                        let after = read(&ctx)?;
                        let repeated = read(&ctx)? == after;
                        Ok::<_, Error>((result, after, repeated))
                    }
                };
                let (passed, waited) = futures_util::future::join(pass, wait).await;
                passed?;
                let (result, after, repeated) = waited?;
                let echoed = echo(&ctx, &spec, &queue, after.clone()).await?;
                Ok(json!({"before": before, "satisfied": result == ConditionWaitResult::Satisfied,
                    "after": after, "echoed": echoed, "repeated_reads_equal": repeated}))
            }
        });
        worker.declare_workflow_signals(&name, &[spec.approve.as_str()]).expect("declare signals");
    }

    // two-waits: two concurrent root marked waits on separate signals.
    {
        let owned = spec.clone();
        let name = spec.type_of("two-waits");
        worker.register_workflow(name.clone(), move |ctx: WorkflowContext, args: Value| {
            let spec = owned.clone();
            async move {
                let queue = queue_of(&args);
                echo(&ctx, &spec, &queue, json!("anchor")).await?;
                let before = read(&ctx)?;
                let branch = |key: String, signal: String| {
                    let ctx = ctx.clone();
                    let spec = spec.clone();
                    async move {
                        let reads = ctx.clone();
                        let result = ctx
                            .wait_condition(spec.options(&key, None), move || has_signal(&reads, &signal))
                            .await?;
                        let after = read(&ctx)?;
                        let repeated = read(&ctx)? == after;
                        Ok::<_, Error>((result, after, repeated))
                    }
                };
                let (first, second) = futures_util::future::join(
                    branch(spec.key.clone(), spec.approve.clone()),
                    branch(spec.second_key.clone(), spec.second_approve.clone()),
                )
                .await;
                let (first_result, after_first, first_repeated) = first?;
                let (second_result, after_second, second_repeated) = second?;
                let echoed = echo(&ctx, &spec, &queue, json!([after_first, after_second])).await?;
                Ok(json!({"before": before,
                    "satisfied": first_result == ConditionWaitResult::Satisfied
                        && second_result == ConditionWaitResult::Satisfied,
                    "after_first": after_first, "after_second": after_second, "echoed": echoed,
                    "repeated_reads_equal": first_repeated && second_repeated}))
            }
        });
        worker
            .declare_workflow_signals(&name, &[spec.approve.as_str(), spec.second_approve.as_str()])
            .expect("declare signals");
    }
}

/// Write Rust's occurrence IDs and predicate identity into a shared history.
fn with_identity(vectors: &Value, history: &Value) -> Value {
    let identity = &vectors["binding_identity"]["rust"];
    let prefix = identity["occurrence_prefix"].as_str().expect("occurrence_prefix");
    let fingerprint = identity["condition_definition_fingerprint"].as_str().expect("fingerprint");
    let mut rows = history.clone();
    for event in rows.as_array_mut().expect("history rows") {
        let kind = event["event_type"].as_str().unwrap_or_default().to_owned();
        let payload = event["payload"].as_object_mut().expect("payload");
        if let Some(ordinal) = payload.remove("condition_wait_occurrence_ordinal") {
            payload.insert("condition_wait_occurrence_id".into(), json!(format!("{prefix}{ordinal}")));
            if kind.starts_with("ConditionWait") {
                payload.insert("condition_definition_fingerprint".into(), json!(fingerprint));
            }
        }
    }
    rows
}

fn completion_result(commands: &[Value]) -> Option<Value> {
    let completion = commands.iter().find(|command| command["type"] == "complete_workflow")?;
    let envelope: PayloadEnvelope = serde_json::from_value(completion["result"].clone()).ok()?;
    durable_workflow::decode_payload::<Value>(&envelope).ok()
}

fn offline(vectors: &Value, spec: &Spec) -> Map<String, Value> {
    let mut worker = Worker::new(Client::new("http://127.0.0.1:9").expect("client"), "conformance");
    register(&mut worker, spec);
    let environment = WorkflowEnvironment::from_worker(worker);
    let mut observations = Map::new();
    for case in vectors["cases"].as_array().expect("cases") {
        if !case["bindings"].as_array().is_some_and(|bindings| bindings.contains(&json!("rust"))) {
            continue;
        }
        let id = case["id"].as_str().expect("case id");
        let history = WorkflowHistory::from_history(
            &spec.type_of(case["workflow"].as_str().expect("case workflow")),
            case["input"].clone(),
            json!({"workflow_id": case["workflow_id"], "run_id": case["run_id"],
                "events": with_identity(vectors, &case["history"])}),
        )
        .unwrap_or_else(|error| panic!("{id}: history: {error}"));
        let report = environment.replay(&history).unwrap_or_else(|error| panic!("{id}: {error}"));
        assert!(report.completed, "{id}: replay did not complete");
        let result = completion_result(&report.commands).unwrap_or_else(|| panic!("{id}: no complete_workflow"));
        observations.insert(id.to_owned(), result);
    }
    observations
}

fn client(url: &str, token: &str) -> Client {
    Client::builder(url).token(Some(token.to_owned())).build().expect("client")
}

async fn count(client: &Client, workflow_id: &str, run_id: &str, wanted: &str) -> usize {
    match client.export_workflow_history(workflow_id, run_id).await {
        Ok(export) => export["history_events"]
            .as_array()
            .map_or(0, |events| events.iter().filter(|event| event["type"] == wanted || event["event_type"] == wanted).count()),
        Err(_) => 0,
    }
}

/// Wait for `at_least` events of `wanted`; on timeout record the failure and return.
async fn until_events(client: Client, workflow_id: String, run_id: String, wanted: String, at_least: usize,
                      failure: Failure) {
    let deadline = tokio::time::Instant::now() + Duration::from_secs(90);
    while count(&client, &workflow_id, &run_id, &wanted).await < at_least {
        if failure.lock().unwrap().is_some() {
            return;
        }
        if tokio::time::Instant::now() >= deadline {
            failure.lock().unwrap().get_or_insert(format!("fewer than {at_least} {wanted} events after 90s"));
            return;
        }
        tokio::time::sleep(Duration::from_millis(100)).await;
    }
}

/// The first stage failure of a live scenario; the scenario is then reported, not aborted.
type Failure = Arc<std::sync::Mutex<Option<String>>>;

async fn live(vectors: &Value, spec: &Spec, url: &str, token: &str, profile: &str) -> Map<String, Value> {
    let workflow_worker = |queue: &str, name: &str| {
        let mut worker = Worker::new(client(url, token), queue)
            .worker_id(format!("{queue}-{name}"))
            .poll_timeout(Duration::from_secs(1));
        register(&mut worker, spec);
        worker
    };
    let activity_worker = |queue: &str, name: &str| {
        let mut worker = Worker::new(client(url, token), queue)
            .worker_id(format!("{queue}-{name}"))
            .poll_timeout(Duration::from_secs(1));
        worker.register_activity(spec.activity.clone(), |_ctx, args: Value| async move {
            Ok(args.get(0).cloned().unwrap_or(args))
        });
        worker
    };
    let control = client(url, token);
    let mut observations = Map::new();
    for scenario in vectors["live"]["scenarios"].as_array().expect("live scenarios") {
        if !scenario["bindings"].as_array().is_some_and(|bindings| bindings.contains(&json!("rust")))
            || scenario["native_profile"] != profile
        {
            continue;
        }
        let id = scenario["id"].as_str().expect("scenario id");
        let suffix = durable_workflow::Uuid::new_v4().simple().to_string();
        let queue = format!("cr-rust-{id}-{}", &suffix[..8]);
        let activities = format!("{queue}-activities");
        let workflow_type = spec.type_of(scenario["workflow"].as_str().expect("scenario workflow"));
        let handle = control
            .start_workflow(&workflow_type, &queue, &format!("{queue}-run"), json!([activities]))
            .await
            .unwrap_or_else(|error| panic!("{id}: start: {error}"));
        let (workflow_id, run_id) = (handle.workflow_id.clone(), handle.run_id.clone().expect("run id"));
        let failure: Failure = Arc::default();
        let until = |wanted: &str, at_least: u64| {
            until_events(control.clone(), workflow_id.clone(), run_id.clone(), wanted.to_owned(), at_least as usize,
                         failure.clone())
        };
        // A stage that never reaches its event records the scenario as failed
        // with the run's export, and the remaining scenarios still run.
        let failed = |stage: &str| {
            let reason = failure.lock().unwrap().clone();
            reason.map(|reason| format!("{stage}: {reason}"))
        };
        macro_rules! bail_if_failed {
            ($stage:expr) => {
                if let Some(error) = failed($stage) {
                    let export = control.export_workflow_history(&workflow_id, &run_id).await.unwrap_or(Value::Null);
                    observations.insert(id.to_owned(), json!({"workflow_id": workflow_id, "run_id": run_id,
                        "error": error, "history": export["history_events"]}));
                    continue;
                }
            };
        }

        // 1. The first execution runs until every scenario wait is open.
        let opened = scenario["opened_waits"].as_u64().expect("opened_waits");
        let (first, first_activities) = (workflow_worker(&queue, "first"), activity_worker(&activities, "activities-first"));
        let (a, b) = tokio::join!(
            first.run_until(until("ConditionWaitOpened", opened)),
            first_activities.run_until(until("ConditionWaitOpened", opened)),
        );
        a.and(b).unwrap_or_else(|error| panic!("{id}: first worker: {error}"));
        drop((first, first_activities));
        bail_if_failed!("first execution");

        // 2-3. A fresh replacement takes the resuming task and runs past the wait.
        let replacement = workflow_worker(&queue, "replacement");
        let steps = scenario["steps"].as_array().expect("steps").clone();
        let scheduled = scenario["scheduled_activities"].as_u64().expect("scheduled_activities");
        let driver = {
            let handle = handle.clone();
            let until = &until;
            async move {
                let mut updates = Vec::new();
                for step in steps {
                    match step["kind"].as_str() {
                        Some("signal") => {
                            handle.signal(step["name"].as_str().expect("signal"), json!([])).await.expect("signal");
                        }
                        Some("update") => {
                            let (handle, name, arguments) =
                                (handle.clone(), step["name"].as_str().expect("update").to_owned(), step["arguments"].clone());
                            updates.push(tokio::spawn(async move { handle.update(&name, arguments, None).await }));
                        }
                        _ => {
                            until(step["event_type"].as_str().expect("event_type"), step["count"].as_u64().expect("count"))
                                .await
                        }
                    }
                }
                until("ActivityScheduled", scheduled).await;
                updates
            }
        };
        let (worker_outcome, updates) = {
            let (sender, receiver) = tokio::sync::oneshot::channel();
            let driven = async move {
                let updates = driver.await;
                let _ = sender.send(updates);
            };
            let outcome = replacement.run_until(driven).await;
            (outcome, receiver.await.expect("driver finished"))
        };
        worker_outcome.unwrap_or_else(|error| panic!("{id}: replacement worker: {error}"));
        drop(replacement);
        bail_if_failed!("replacement");

        // 4. A cold Worker replays the passed wait and completes the run.
        let (cold, cold_activities) = (workflow_worker(&queue, "cold"), activity_worker(&activities, "activities-cold"));
        let terminal = || {
            let (handle, failure) = (handle.clone(), failure.clone());
            async move {
                let deadline = tokio::time::Instant::now() + Duration::from_secs(120);
                loop {
                    if handle.describe().await.is_ok_and(|description| description.is_terminal()) {
                        break;
                    }
                    if tokio::time::Instant::now() >= deadline {
                        failure.lock().unwrap().get_or_insert("the run did not complete after 120s".into());
                        break;
                    }
                    tokio::time::sleep(Duration::from_millis(200)).await;
                }
            }
        };
        let (a, b) = tokio::join!(cold.run_until(terminal()), cold_activities.run_until(terminal()));
        a.and(b).unwrap_or_else(|error| panic!("{id}: cold worker: {error}"));
        bail_if_failed!("cold replacement");
        for update in updates {
            update.await.expect("update task").unwrap_or_else(|error| panic!("{id}: update: {error}"));
        }
        let result = handle
            .result(WorkflowResultOptions::default())
            .await
            .unwrap_or_else(|error| panic!("{id}: result: {error}"));

        // 5. Offline replay of the export with the same workflow code.
        let export = control
            .export_workflow_history(&workflow_id, &run_id)
            .await
            .unwrap_or_else(|error| panic!("{id}: export: {error}"));
        let history = WorkflowHistory::from_export(export.clone()).unwrap_or_else(|error| panic!("{id}: {error}"));
        let report = WorkflowEnvironment::from_worker(workflow_worker(&queue, "offline"))
            .replay(&history)
            .unwrap_or_else(|error| panic!("{id}: offline replay: {error}"));
        let offline_result = completion_result(&report.commands).unwrap_or(Value::Null);
        observations.insert(id.to_owned(), json!({"workflow_id": workflow_id, "run_id": run_id,
            "result": result, "offline_result": offline_result, "history": export["history_events"]}));
    }
    observations
}

pub fn main(vectors: Value, args: &[String]) {
    let spec = Spec::new(&vectors);
    let (mode, observations) = if args.len() > 4 && args[2] == "--live" {
        let token = std::env::var("DURABLE_WORKFLOW_AUTH_TOKEN").unwrap_or_else(|_| "test-token".into());
        let runtime = tokio::runtime::Builder::new_multi_thread().worker_threads(2).enable_all().build().expect("runtime");
        ("live", runtime.block_on(live(&vectors, &spec, &args[3], &token, &args[4])))
    } else {
        ("offline", offline(&vectors, &spec))
    };
    println!("{}", json!({"binding": "rust", "mode": mode,
        "sdk_version": std::env::var("DW_RUST_SDK_VERSION").unwrap_or_default(), "observations": observations}));
}
