//! The workflow of ../../../overlaps-v1.json: a scope in a scope, and both are cancelled.
use std::time::Duration;

use durable_workflow::{json, CancellationPolicy, CancellationScope, ParallelOperation, Result, Value, Worker, WorkflowContext};

use crate::{cancelled, once, opened};

async fn refund(ctx: &WorkflowContext, label: &str) -> Result<()> {
    let _shield = ctx.cancellation_shield()?;
    ctx.activity("matrix.refund", json!([label, 1])).await.map(|_| ())
}

async fn in_inner(outer: &CancellationScope, case: &Value) -> Result<()> {
    let inner = outer.context().open_cancellation_scope(false).await?;
    let at = inner.context();
    let options = once()
        .task_queue(case["silent"].as_str().unwrap_or_default())
        .start_to_close_timeout(Duration::from_secs(600))
        .cancellation_policy(CancellationPolicy::WaitCancellationCompleted);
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

async fn in_outer(ctx: &WorkflowContext, case: &Value) -> Result<()> {
    let outer = ctx.open_cancellation_scope(false).await?;
    if let Err(error) = in_inner(&outer, case).await {
        if !cancelled(&error) {
            return Err(error);
        }
        refund(ctx, "inner").await?;
    }
    outer.context().sleep(Duration::from_secs(600)).await
}

async fn run(ctx: WorkflowContext, case: Value) -> Result<Value> {
    if let Err(error) = in_outer(&ctx, &case).await {
        if !cancelled(&error) {
            return Err(error);
        }
        refund(&ctx, "outer").await?;
        if case["by"] == "client" {
            return Err(error);
        }
    }
    ctx.activity("matrix.step", json!(["after"])).await
}

pub fn register(worker: &mut Worker) -> Result<()> {
    worker.register_workflow("matrix.overlap", |ctx, input: Value| async move { run(ctx, input[0].clone()).await });
    worker.register_update("matrix.overlap", "cancel", |ctx, input: Value| async move {
        ctx.request_scope_cancellation(&opened(&ctx, usize::from(input[0] == "inner"))?, Some("stop"))?;
        Ok(json!("asked"))
    });
    Ok(())
}
