//! The workflow of ../../../awaits-v1.json: a step of a scope is awaited outside of it.
use std::{env, future::Future, pin::Pin, time::Duration};

use durable_workflow::{json, ActivityOptions, CancellationPolicy, ChildWorkflowOptions, ParallelOperation, Result, Value, Worker, WorkflowContext};

use crate::{cancelled, opened};

type Step = Pin<Box<dyn Future<Output = Result<()>> + Send>>;

/// Starts the step, and leaves the scope while it's open.
async fn begin(at: &WorkflowContext, case: &Value) -> Result<Step> {
    let first = ParallelOperation::activity("matrix.step", json!(["first"]));
    let idle = ActivityOptions::new().task_queue(case["idle"].as_str().unwrap_or_default());
    // The Server only takes a race of different kinds of steps.
    let race = match case["step"].as_str().unwrap_or_default() {
        "child" => {
            let options = ChildWorkflowOptions::new(env::var("TASK_QUEUE").unwrap_or_default()).cancellation_policy(CancellationPolicy::TryCancel);
            let step = at.start(at.start_child_workflow("matrix.sleeper", options, json!([{ "seconds": 600 }])));
            return Ok(Box::pin(async move { step.await.map(|_| ()) }));
        }
        "activity" => vec![ParallelOperation::activity_with_options("matrix.step", idle, json!(["idle"])), ParallelOperation::timer(Duration::from_secs(1))],
        _ => vec![ParallelOperation::timer(Duration::from_secs(600)), first],
    };
    let ended = at.select(race).await?;
    Ok(Box::pin(async move {
        for step in ended.remaining() {
            step.await_result().await?;
        }
        Ok(())
    }))
}

async fn refund(ctx: &WorkflowContext, label: &str) -> Result<()> {
    let _shield = ctx.cancellation_shield()?;
    ctx.activity("matrix.refund", json!([label, 1])).await.map(|_| ())
}

async fn run(ctx: WorkflowContext, case: Value) -> Result<Value> {
    let input = &case;
    let step = ctx.cancellation_scope(false, |at| async move { begin(&at, input).await }).await?;
    if case["order"] == "run_first" {
        let _shield = ctx.cancellation_shield()?;
        ctx.sleep(Duration::from_secs(4)).await?;
    }
    match step.await {
        Err(error) if cancelled(&error) => refund(&ctx, "step").await?,
        other => other?,
    }
    if case["order"] == "run_first" {
        return Ok(json!("done"));
    }
    if let Err(error) = ctx.sleep(Duration::from_secs(600)).await {
        if cancelled(&error) {
            refund(&ctx, "run").await?;
        }
        return Err(error);
    }
    Ok(json!("never cancelled"))
}

pub fn register(worker: &mut Worker) {
    worker.register_workflow("matrix.await", |ctx, input: Value| async move { run(ctx, input[0].clone()).await });
    worker.register_update("matrix.await", "cancel", |ctx, _| async move {
        ctx.request_scope_cancellation(&opened(&ctx, 0)?, Some("stop"))?;
        Ok(json!("asked"))
    });
}
