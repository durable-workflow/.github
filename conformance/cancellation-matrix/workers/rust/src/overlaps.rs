//! The workflow of ../../../overlaps-v1.json: a scope in a scope, and both are cancelled.
use std::time::Duration;

use durable_workflow::{json, CancellationPolicy, CancellationScope, ChildWorkflowOptions, Error, ParallelOperation, Result, Value, Worker, WorkflowContext};

use crate::{cancelled, once, opened};

async fn refund(ctx: &WorkflowContext, label: &str) -> Result<()> {
    let _shield = ctx.cancellation_shield()?;
    ctx.activity("matrix.refund", json!([label, 1])).await.map(|_| ())
}

fn this_scope(ctx: &WorkflowContext) -> Result<CancellationScope> {
    ctx.current_cancellation_scope().ok_or_else(|| Error::WorkerLoop("the code isn't in a scope".into()))
}

async fn in_inner(outer: &WorkflowContext, case: &Value) -> Result<()> {
    outer.cancellation_scope(false, |at| async move { silent(&this_scope(outer)?, &at, case).await }).await
}

async fn silent(outer: &CancellationScope, at: &WorkflowContext, case: &Value) -> Result<()> {
    let inner = this_scope(at)?;
    if case["timer"] == true {
        at.sleep(Duration::from_secs(8)).await?;
        return at.sleep(Duration::from_secs(600)).await;
    }
    if case["child"].is_object() {
        let options = ChildWorkflowOptions::new(std::env::var("TASK_QUEUE").unwrap_or_default()).cancellation_policy(CancellationPolicy::WaitCancellationCompleted);
        let child = ParallelOperation::child_workflow("matrix.refund", options, json!([case["child"]]));
        at.select(vec![child, ParallelOperation::timer(Duration::from_secs(1))]).await?;
        {
            let _shield = at.cancellation_shield()?;
            at.sleep(Duration::from_secs(4)).await?;
        }
        return at.sleep(Duration::from_secs(600)).await;
    }
    let policy = if case["by"] == "later" { CancellationPolicy::TryCancel } else { CancellationPolicy::WaitCancellationCompleted };
    let options = once()
        .task_queue(case["silent"].as_str().unwrap_or_default())
        .start_to_close_timeout(Duration::from_secs(600))
        .cancellation_policy(policy);
    if case["by"] == "later" {
        let stopped = at.start(at.activity_with_options("matrix.silent", options, json!([])));
        inner.cancel(Some("stop"))?;
        return stopped.await.map(|_| ());
    }
    if case["by"] != "workflow" {
        return at.activity_with_options("matrix.silent", options, json!([])).await.map(|_| ());
    }
    let silent = ParallelOperation::activity_with_options("matrix.silent", options, json!([]));
    at.select(vec![silent, ParallelOperation::timer(Duration::from_secs(2))]).await?;
    match case["time"].as_u64().unwrap_or_default() {
        0 => inner.cancel(Some("stop"))?,
        seconds => inner.cancel_with_cleanup_timeout(Some("stop"), Duration::from_secs(seconds))?,
    }
    outer.cancel(Some("stop"))?;
    at.sleep(Duration::from_secs(600)).await
}

async fn in_outer(ctx: &WorkflowContext, outer: &WorkflowContext, case: &Value) -> Result<()> {
    if case["by"] == "later" {
        this_scope(outer)?.cancel(Some("stop"))?;
        refund(ctx, "inner").await?;
        return in_inner(outer, case).await;
    }
    if let Err(error) = in_inner(outer, case).await {
        if !cancelled(&error) {
            return Err(error);
        }
        refund(ctx, "inner").await?;
        if case["by"] == "signal" {
            return Err(error);
        }
    }
    outer.sleep(Duration::from_secs(600)).await
}

pub async fn run(ctx: WorkflowContext, case: Value) -> Result<Value> {
    let (root, input) = (&ctx, &case);
    if let Err(error) = ctx.cancellation_scope(false, |outer| async move { in_outer(root, &outer, input).await }).await {
        if !cancelled(&error) {
            return Err(error);
        }
        refund(&ctx, "outer").await?;
        if case["by"] == "client" || case["by"] == "signal" {
            return Err(error);
        }
    }
    ctx.activity("matrix.step", json!(["after"])).await
}

pub fn register(worker: &mut Worker) -> Result<()> {
    worker.register_workflow("matrix.overlap", |ctx, input: Value| async move { run(ctx, input[0].clone()).await });
    crate::signals::declare(worker, "matrix.overlap", &["note"])?;
    worker.register_update("matrix.overlap", "cancel", |ctx, input: Value| async move {
        ctx.request_scope_cancellation(&opened(&ctx, usize::from(input[0] == "inner"))?, Some("stop"))?;
        Ok(json!("asked"))
    });
    Ok(())
}
