//! The workflow of ../../../awaits-v1.json: a step of a scope is awaited outside of it.
use std::{env, future::Future, pin::Pin, time::Duration};

use durable_workflow::{json, ActivityOptions, CancellationPolicy, ChildWorkflowOptions, ParallelOperation, Result, Value, Worker, WorkflowContext};

use crate::{cancelled, opened};

type Step = Pin<Box<dyn Future<Output = Result<()>> + Send>>;

/// Starts the step, and leaves the scope while it's open.
async fn begin(at: &WorkflowContext, case: &Value) -> Result<Step> {
    let first = ParallelOperation::activity("matrix.step", json!(["first"]));
    let idle = ActivityOptions::new().task_queue(case["idle"].as_str().unwrap_or_default());
    let _shield = if case["within"] == "cleanup" {
        if let Some(scope) = at.current_cancellation_scope() {
            scope.cancel(Some("stop"))?;
        }
        match at.sleep(Duration::from_secs(600)).await {
            Err(error) if cancelled(&error) => {}
            other => other?,
        }
        Some(at.cancellation_shield()?)
    } else {
        None
    };
    let seconds = Duration::from_secs(case["seconds"].as_u64().unwrap_or_default());
    // The Server only takes a race of different kinds of steps.
    let race = match case["step"].as_str().unwrap_or_default() {
        "child" => {
            let options = ChildWorkflowOptions::new(env::var("TASK_QUEUE").unwrap_or_default()).cancellation_policy(CancellationPolicy::TryCancel);
            let step = {
                let _shield = (case["within"] == "own_shield").then(|| at.cancellation_shield()).transpose()?;
                at.start(at.start_child_workflow("matrix.sleeper", options, json!([{ "seconds": case["seconds"] }])))
            };
            if shielded(case) && case["within"] != "run_shield" {
                {
                    let _shield = at.cancellation_shield()?;
                    at.sleep(Duration::from_secs(4)).await?;
                }
                if let Some(scope) = at.current_cancellation_scope() {
                    scope.cancel(Some("stop"))?;
                }
            }
            if case["within"] == "in_shield" {
                let _shield = at.cancellation_shield()?;
                step.await?;
                return Ok(Box::pin(async { Ok(()) }));
            }
            return Ok(Box::pin(async move { step.await.map(|_| ()) }));
        }
        "activity" => vec![ParallelOperation::activity_with_options("matrix.step", idle, json!(["idle"])), ParallelOperation::timer(Duration::from_secs(1))],
        _ => vec![ParallelOperation::timer(seconds), first],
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

fn shielded(case: &Value) -> bool {
    case["within"].as_str().is_some_and(|within| within.ends_with("shield"))
}

/// Waits for the step at `at`.
async fn finish(ctx: &WorkflowContext, at: &WorkflowContext, step: Step, case: &Value) -> Result<Value> {
    let ended = {
        let _shield = shielded(case).then(|| at.cancellation_shield()).transpose()?;
        if case["within"] == "run_shield" {
            at.sleep(Duration::from_secs(4)).await?;
        }
        step.await
    };
    match ended {
        Err(error) if cancelled(&error) => refund(ctx, "step").await?,
        other => other?,
    }
    if case["order"] == "alone" || case["order"] == "run_first" && case["within"] == "" {
        return Ok(json!("done"));
    }
    if let Err(error) = at.sleep(Duration::from_secs(600)).await {
        if cancelled(&error) {
            refund(ctx, "run").await?;
        }
        return Err(error);
    }
    Ok(json!("never cancelled"))
}

async fn body(ctx: &WorkflowContext, at: &WorkflowContext, case: &Value) -> Result<Value> {
    let step = at.cancellation_scope(false, |inner| async move { begin(&inner, case).await }).await?;
    if case["order"] == "run_first" && !shielded(case) {
        let _shield = at.cancellation_shield()?;
        at.sleep(Duration::from_secs(4)).await?;
    }
    if case["within"] == "beside" {
        return at.cancellation_scope(false, |second| async move { finish(ctx, &second, step, case).await }).await;
    }
    finish(ctx, at, step, case).await
}

pub async fn run(ctx: WorkflowContext, case: Value) -> Result<Value> {
    let (run, input) = (&ctx, &case);
    if case["within"].as_str().is_some_and(|within| within.starts_with("outer")) {
        return ctx.cancellation_scope(false, |outer| async move { body(run, &outer, input).await }).await;
    }
    body(run, run, input).await
}

pub fn register(worker: &mut Worker) {
    worker.register_workflow("matrix.await", |ctx, input: Value| async move { run(ctx, input[0].clone()).await });
    worker.register_update("matrix.await", "cancel", |ctx, input: Value| async move {
        ctx.request_scope_cancellation(&opened(&ctx, usize::from(input[0] == "second"))?, Some("stop"))?;
        Ok(json!("asked"))
    });
}
