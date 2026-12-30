//! The workflow of ../../../handles-v1.json: it waits for a handle, goes on, and is cancelled at the next step.
use std::{
    env,
    sync::atomic::{AtomicBool, Ordering},
    time::Duration,
};

use durable_workflow::{json, ActivityOptions, ChildWorkflowOptions, ConditionWaitOptions, Error, ParallelOperation, Result, Value, Worker, WorkflowContext};

use crate::{cancelled, opened};

/// The result of a race's member that didn't win.
async fn loser(ctx: &WorkflowContext, member: ParallelOperation, seconds: u64) -> Result<()> {
    let ended = ctx.select(vec![member, ParallelOperation::timer(Duration::from_secs(seconds))]).await?;
    for handle in ended.remaining() {
        handle.await_result().await?;
    }
    Ok(())
}

async fn body(ctx: &WorkflowContext, case: &Value, past: &AtomicBool) -> Result<()> {
    let options = || ChildWorkflowOptions::new(env::var("TASK_QUEUE").unwrap_or_default());
    let quick = || ParallelOperation::activity("matrix.step", json!(["quick"]));
    let queue = || ActivityOptions::new().task_queue(case["idle"].as_str().unwrap_or_default());
    let idle = || ParallelOperation::activity_with_options("matrix.step", queue(), json!(["idle"]));
    match case["handle"].as_str().unwrap_or_default() {
        "started_child" => {
            let child = ctx.start(ctx.start_child_workflow("matrix.sleeper", options(), json!([{ "seconds": 3 }])));
            ctx.sleep(Duration::from_secs(1)).await?;
            child.await?;
        }
        "started_activity" => {
            let activity = ctx.start(ctx.activity("matrix.refund", json!(["1", 3])));
            ctx.sleep(Duration::from_secs(1)).await?;
            activity.await?;
        }
        "activity" => loser(ctx, ParallelOperation::activity("matrix.refund", json!(["1", 3])), 1).await?,
        "child" => loser(ctx, ParallelOperation::child_workflow("matrix.sleeper", options(), json!([{ "seconds": 3 }])), 1).await?,
        "timer" => loser(ctx, quick(), 3).await?,
        "winner" => {
            let ended = ctx.select(vec![quick(), ParallelOperation::timer(Duration::from_secs(600))]).await?;
            ended.winner.await_result().await?;
        }
        "cancelled" => {
            let ended = ctx.select(vec![idle(), ParallelOperation::timer(Duration::from_secs(1))]).await?;
            for handle in ended.remaining() {
                handle.cancel().await?;
            }
        }
        "version" => {
            ctx.get_version("again", 1, 1)?;
            ctx.sleep(Duration::from_secs(1)).await?;
            ctx.get_version("again", 1, 1)?;
        }
        form @ ("shield" | "open_shield") => {
            let seconds = if form == "shield" { 3 } else { 6 };
            let refund = ParallelOperation::activity("matrix.refund", json!(["1", seconds]));
            let ended = ctx.select(vec![refund, ParallelOperation::timer(Duration::from_secs(1))]).await?;
            let _shield = ctx.cancellation_shield()?;
            for handle in ended.remaining() {
                handle.await_result().await?;
            }
        }
        other => return Err(Error::WorkerLoop(format!("no such handle: {other}"))),
    }
    past.store(true, Ordering::Relaxed);
    match case["next"].as_str().unwrap_or_default() {
        "timer" => ctx.sleep(Duration::from_secs(600)).await,
        "activity" => ctx.activity_with_options("matrix.step", queue(), json!(["idle"])).await.map(|_| ()),
        "race" => ctx.select(vec![idle(), ParallelOperation::timer(Duration::from_secs(600))]).await.map(|_| ()),
        "child" => ctx.start_child_workflow("matrix.sleeper", options(), json!([{ "seconds": 600 }])).await.map(|_| ()),
        "group" => ctx.parallel(vec![idle(), ParallelOperation::timer(Duration::from_secs(600))]).await.map(|_| ()),
        "condition" => ctx.wait_condition(ConditionWaitOptions::new("never", "v1"), || Ok(false)).await.map(|_| ()),
        "handle" => loser(ctx, idle(), 1).await,
        other => Err(Error::WorkerLoop(format!("no such step: {other}"))),
    }
}

pub async fn run(ctx: WorkflowContext, case: Value) -> Result<Value> {
    let past = AtomicBool::new(false);
    let (input, seen) = (&case, &past);
    let ended = if case["place"] == "run" {
        body(&ctx, input, seen).await
    } else {
        ctx.cancellation_scope(false, |scope| async move { body(&scope, input, seen).await }).await
    };
    if let Err(error) = ended {
        if !cancelled(&error) {
            return Err(error);
        }
        let label = if past.load(Ordering::Relaxed) { "cleanup next" } else { "cleanup start" };
        ctx.activity("matrix.step", json!([label])).await?;
        ctx.sleep(Duration::from_secs(1)).await?;
        ctx.activity("matrix.step", json!([label])).await?;
        if case["place"] != "scope" {
            return Err(error);
        }
    }
    ctx.activity("matrix.step", json!(["after"])).await?;
    Ok(json!("went on"))
}

pub fn register(worker: &mut Worker) -> Result<()> {
    worker.register_workflow("matrix.handle", |ctx, input: Value| async move { run(ctx, input[0].clone()).await });
    worker.register_update("matrix.handle", "cancel", |ctx, _| async move {
        ctx.request_scope_cancellation(&opened(&ctx, 0)?, Some("stop"))?;
        Ok(json!("asked"))
    });
    Ok(())
}
