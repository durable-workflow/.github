//! The workflow of ../../../kept-v1.json: the run is cancelled while an activity runs, and the activity then ends normally.
use std::{env, time::Duration};

use durable_workflow::{json, ActivityOptions, CancellationPolicy, ChildWorkflowOptions, ConditionWaitOptions, Error, ParallelOperation, ParentClosePolicy, Result, Value, Worker, WorkflowContext};

use crate::cancelled;

async fn work(ctx: &WorkflowContext, first: &str, between: &str, then: &str) -> Result<()> {
    let queue = env::var("TASK_QUEUE").unwrap_or_default();
    let child = || ctx.start(ctx.start_child_workflow("matrix.sleeper", ChildWorkflowOptions::new(queue.clone()), json!([{ "seconds": 600 }])));
    let _timer = (first == "timer").then(|| ctx.start(ctx.sleep(Duration::from_secs(600))));
    let _child = (first == "child" || first == "children").then(child);
    let _other = (first == "children").then(child);
    let member = || ParallelOperation::child_workflow("matrix.sleeper", ChildWorkflowOptions::new(queue.clone()), json!([{ "seconds": 600 }]));
    let _group = (first == "group").then(|| ctx.start(ctx.parallel(vec![member(), member()])));
    let _condition = (first == "condition").then(|| ctx.start(ctx.wait_condition(ConditionWaitOptions::new("never", "v1"), || Ok(false))));
    let already = || ctx.wait_condition(ConditionWaitOptions::new("already", "v1"), || Ok(true));
    let held = || ctx.start(ctx.local_activity("matrix.held", json!(["kept"])));
    if first == "started" {
        let local = held();
        already().await?;
        local.await?;
    }
    if first == "left" {
        let _local = held();
        let options = ChildWorkflowOptions::new(queue.clone()).parent_close_policy(ParentClosePolicy::Abandon);
        let _child = ctx.start(ctx.start_child_workflow("matrix.sleeper", options, json!([{ "seconds": 1 }])));
        return Ok(());
    }
    if first.starts_with("shield_") {
        let shield = ctx.cancellation_shield()?;
        ctx.sleep(Duration::from_secs(3)).await?;
        let timer = (first == "shield_timer").then(|| ctx.start(ctx.sleep(Duration::from_secs(600))));
        let started = (first == "shield_child").then(child);
        let group = (first == "shield_group").then(|| ctx.start(ctx.parallel(vec![member(), member()])));
        ctx.local_activity("matrix.held", json!(["kept"])).await?;
        drop(shield);
        if let Some(timer) = timer {
            timer.await?;
        }
        if let Some(started) = started {
            started.await?;
        }
        if let Some(group) = group {
            group.await?;
        }
    }
    if first == "loser" {
        ctx.select(vec![member(), ParallelOperation::timer(Duration::from_secs(1))]).await?;
    }
    if first == "decided" {
        ctx.select(vec![member(), ParallelOperation::condition(ConditionWaitOptions::new("already", "v1"), || Ok(true))]).await?;
    }
    if !matches!(first, "abandon" | "started") && !first.starts_with("shield_") {
        ctx.local_activity("matrix.held", json!(["kept"])).await?;
    }
    match between {
        "again" => {
            ctx.local_activity("matrix.held", json!(["again"])).await?;
        }
        "fails" => {
            if let Err(error) = ctx.local_activity("matrix.held", json!(["fails"])).await {
                if !matches!(error, Error::ActivityFailed(_)) {
                    return Err(error);
                }
            }
        }
        "value" => {
            ctx.side_effect(|| "between".to_string())?;
        }
        "marker" => {
            ctx.get_version("between", 1, 1)?;
        }
        _ => {}
    }
    if then == "nested" {
        ctx.cancellation_scope(false, |at| async move {
            at.cancellation_scope(false, |inner| async move { inner.activity("matrix.step", json!(["in the scope"])).await }).await
        })
        .await?;
    }
    if then == "scope" {
        ctx.cancellation_scope(false, |at| async move { at.activity("matrix.step", json!(["in the scope"])).await }).await?;
    }
    if then == "child" {
        child().await?;
    }
    ctx.sleep(Duration::from_secs(600)).await
}

/// The workflow, for the worker and for a replay.
pub async fn kept(ctx: WorkflowContext, input: Value) -> Result<Value> {
    let first = input[0]["first"].as_str().unwrap_or_default();
    let ended = work(&ctx, first, input[0]["between"].as_str().unwrap_or_default(), input[0]["then"].as_str().unwrap_or_default()).await;
    if ended.as_ref().is_err_and(cancelled) {
        if first == "abandon" {
            let options = ActivityOptions::new().cancellation_policy(CancellationPolicy::Abandon).schedule_to_close_timeout(Duration::from_secs(300));
            ctx.activity_with_options("matrix.held", options, json!(["kept"])).await?;
        } else {
            ctx.activity("matrix.step", json!(["tidy"])).await?;
        }
    }
    ended.map(|()| Value::Null)
}

pub fn register(worker: &mut Worker) {
    worker.register_workflow("matrix.kept", kept);
}
