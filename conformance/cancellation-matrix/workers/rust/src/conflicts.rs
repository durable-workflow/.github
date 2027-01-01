//! The workflow of ../../../conflicts-v1.json: something changes between a worker's reading of the history and its answer.
use std::{
    sync::{
        atomic::{AtomicBool, Ordering::SeqCst},
        Arc,
    },
    time::Duration,
};

use durable_workflow::{json, ActivityOptions, CancellationPolicy, ChildWorkflowOptions, ConditionWaitOptions, Error, ParallelOperation, Result, Value, Worker, WorkflowContext};

use crate::{cancelled, opened, this_scope};

async fn in_scope(at: &WorkflowContext, case: &Value) -> Result<()> {
    if case["how"] == "answered" {
        let options = ActivityOptions::new()
            .task_queue(case["idle"].as_str().unwrap_or_default())
            .start_to_close_timeout(Duration::from_secs(600))
            .cancellation_policy(CancellationPolicy::WaitCancellationCompleted);
        return at.activity_with_options("matrix.step", options, json!(["idle"])).await.map(|_| ());
    }
    if case["how"] == "decided" {
        this_scope(at).ok_or_else(|| Error::WorkerLoop("the code isn't in a scope".into()))?.cancel(Some("stop"))?;
        let holds = case["true"] == true;
        let options = ConditionWaitOptions::new("decided", "v1");
        let options = if holds { options } else { options.timeout(Duration::ZERO) };
        if case["race"] == "alone" {
            return at.wait_condition(options, move || Ok(holds)).await.map(|_| ());
        }
        let mut members = vec![ParallelOperation::condition(options, move || Ok(holds)), ParallelOperation::timer(Duration::from_secs(600))];
        if case["race"] == "second" {
            members.reverse();
        }
        return at.select(members).await.map(|_| ());
    }
    at.select(vec![ParallelOperation::signal("arrive"), ParallelOperation::signal("arrive")]).await?;
    at.wait_signal("other").await?;
    this_scope(at).ok_or_else(|| Error::WorkerLoop("the code isn't in a scope".into()))?.cancel(Some("stop"))?;
    at.cancellation_scope(true, |shield| async move { shield.activity("matrix.step", json!(["inner"])).await }).await?;
    at.sleep(Duration::from_secs(600)).await
}

/// What `wait` gives in a scope that has received its cancellation.
fn stopped(wait: Result<()>) -> Result<&'static str> {
    match wait {
        Err(error) if cancelled(&error) => Ok("cancelled"),
        Err(error) => Err(error),
        Ok(()) => Ok("went on"),
    }
}

async fn ready(at: &WorkflowContext) -> Result<Vec<Value>> {
    let quick = ParallelOperation::activity("matrix.step", json!(["quick"]));
    let race = at.select(vec![quick, ParallelOperation::timer(Duration::from_secs(600))]).await?;
    this_scope(at).ok_or_else(|| Error::WorkerLoop("the code isn't in a scope".into()))?.cancel(Some("stop"))?;
    let mut said = vec![json!(stopped(at.sleep(Duration::from_secs(600)).await)?)];
    race.winner.await_result().await?;
    said.push(json!("activity"));
    let there = at.clone();
    at.wait_condition(ConditionWaitOptions::new("condition", "v1"), move || Ok(!there.signals("go")?.is_empty())).await?;
    said.push(json!("condition"));
    at.wait_signal("arrive").await?;
    said.push(json!("signal"));
    let never = at.wait_condition(ConditionWaitOptions::new("never", "v1"), || Ok(false)).await;
    said.push(json!(stopped(never.map(|_| ()))?));
    Ok(said)
}

fn child() -> ParallelOperation {
    let options = ChildWorkflowOptions::new(std::env::var("TASK_QUEUE").unwrap_or_default());
    ParallelOperation::child_workflow("matrix.sleeper", options, json!([{"seconds": 4}]))
}

pub async fn run(ctx: WorkflowContext, case: Value) -> Result<Value> {
    let (input, mut said) = (&case, Vec::new());
    let how = case["how"].as_str().unwrap_or_default();
    if how == "late_behind" {
        let ready = Arc::new(AtomicBool::new(false));
        let seen = ready.clone();
        let condition = ParallelOperation::condition(ConditionWaitOptions::new("ready", "v1"), move || Ok(seen.load(SeqCst)));
        let race = ctx.start(ctx.select(vec![condition, child()]));
        ctx.wait_signal("arrive").await?;
        said.push(ctx.local_activity("matrix.held", json!(["once"])).await?);
        ready.store(true, SeqCst);
        said.push(json!(["condition", "child"][race.await?.index]));
    } else if how.starts_with("late") {
        let there = ctx.clone();
        let is_open = move || Ok(!there.signals("go")?.is_empty());
        let options = ConditionWaitOptions::new("go", "v1");
        if how == "late_race" {
            let child = child();
            ctx.select(vec![ParallelOperation::condition(options, is_open), child]).await?;
        } else {
            ctx.wait_condition(options.timeout(Duration::from_secs(4)), is_open).await?;
        }
        said.push(json!(if ctx.signals("go")?.is_empty() { "late" } else { "met" }));
        said.push(ctx.local_activity("matrix.held", json!(["once"])).await?);
    } else if how == "ready" {
        said = ctx.cancellation_scope(false, |at| async move { ready(&at).await }).await?;
    } else {
        match ctx.cancellation_scope(false, |at| async move { in_scope(&at, input).await }).await {
            Err(error) if cancelled(&error) => {
                if how == "lost_wait" {
                    said.push(json!("inner"));
                }
                said.push(json!("cancelled"));
            }
            ended => {
                ended?;
                if how == "decided" {
                    said.push(json!("went on"));
                }
            }
        }
    }
    said.push(ctx.activity("matrix.step", json!(["after"])).await?);
    Ok(json!(said))
}

pub fn register(worker: &mut Worker) -> Result<()> {
    worker.register_workflow("matrix.conflicts", |ctx, input: Value| async move { run(ctx, input[0].clone()).await });
    crate::signals::declare(worker, "matrix.conflicts", &["arrive", "go", "other"])?;
    worker.register_update("matrix.conflicts", "note", |_, _| async move { Ok(json!("noted")) });
    worker.register_update("matrix.conflicts", "cancel", |ctx, _| async move {
        ctx.request_scope_cancellation(&opened(&ctx, 0)?, Some("stop"))?;
        Ok(json!("asked"))
    });
    Ok(())
}
