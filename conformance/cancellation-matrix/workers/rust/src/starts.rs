//! The workflow of ../../../starts-v1.json: a step is still open when the workflow cancels the scope that it was started in.
use std::{env, future::Future, pin::Pin, time::Duration};

use durable_workflow::{json, ActivityOptions, CancellationPolicy, ChildWorkflowOptions, ConditionWaitOptions, Error, ParallelOperation, Result, Value, Worker, WorkflowContext};

use crate::{cancelled, this_scope};

type Step = Pin<Box<dyn Future<Output = Result<()>> + Send>>;

fn begin(at: &WorkflowContext, case: &Value) -> Result<Step> {
    let options = ChildWorkflowOptions::new(env::var("TASK_QUEUE").unwrap_or_default());
    let options = if case["policy"] == "abandon" { options.cancellation_policy(CancellationPolicy::Abandon) } else { options };
    let idle = ActivityOptions::new().task_queue(case["idle"].as_str().unwrap_or_default());
    Ok(match case["open"].as_str().unwrap_or_default() {
        "activity" => {
            let step = at.start(at.activity_with_options("matrix.step", idle, json!(["idle"])));
            Box::pin(async move { step.await.map(|_| ()) })
        }
        "child" => {
            let step = at.start(at.start_child_workflow("matrix.sleeper", options, json!([{ "seconds": 600 }])));
            Box::pin(async move { step.await.map(|_| ()) })
        }
        "race" => {
            let sleeper = ParallelOperation::child_workflow("matrix.sleeper", options, json!([{ "seconds": 600 }]));
            let step = at.start(at.select(vec![sleeper, ParallelOperation::timer(Duration::from_secs(600))]));
            Box::pin(async move { step.await.map(|_| ()) })
        }
        "timer" => {
            let step = at.start(at.sleep(Duration::from_secs(600)));
            Box::pin(step)
        }
        other => return Err(Error::WorkerLoop(format!("no such step: {other}"))),
    })
}

async fn run(ctx: WorkflowContext, case: Value) -> Result<Value> {
    let input = &case;
    let (scope, open) = ctx.cancellation_scope(false, |at| async move { Ok((this_scope(&at), begin(&at, input)?)) }).await?;
    ctx.sleep(Duration::from_secs(1)).await?;
    scope.ok_or_else(|| Error::WorkerLoop("the code isn't in a scope".into()))?.cancel(Some("stop"))?;
    if case["shield"] == true {
        let _shield = ctx.cancellation_shield()?;
        ctx.sleep(Duration::from_secs(if case["next"] == "none" { 4 } else { 1 })).await?;
    }
    let refund = json!(["next", 0]);
    let next: Option<Step> = match case["next"].as_str().unwrap_or_default() {
        "activity" => {
            let step = ctx.start(ctx.activity("matrix.refund", refund));
            Some(Box::pin(async move { step.await.map(|_| ()) }))
        }
        "remote" => {
            let idle = ActivityOptions::new().task_queue(case["idle"].as_str().unwrap_or_default());
            ctx.activity_with_options("matrix.step", idle, json!(["remote"])).await?;
            None
        }
        "local" => {
            ctx.local_activity("matrix.refund", refund).await?;
            None
        }
        "effect" => {
            ctx.side_effect(|| json!("effect"))?;
            None
        }
        "condition" => {
            ctx.wait_condition(ConditionWaitOptions::new("already", "v1"), || Ok(true)).await?;
            None
        }
        "timer" => Some(Box::pin(ctx.start(ctx.sleep(Duration::from_secs(1))))),
        "child" => {
            let options = ChildWorkflowOptions::new(env::var("TASK_QUEUE").unwrap_or_default());
            let step = ctx.start(ctx.start_child_workflow("matrix.child", options, json!([])));
            Some(Box::pin(async move { step.await.map(|_| ()) }))
        }
        "scope" => {
            ctx.cancellation_scope(false, |at| async move { at.activity("matrix.refund", refund).await }).await?;
            None
        }
        "none" => None,
        other => return Err(Error::WorkerLoop(format!("no such step: {other}"))),
    };
    let ended = if case["awaits"] == true {
        match open.await {
            Ok(()) => "ended",
            Err(error) if cancelled(&error) => "stopped",
            Err(error) => return Err(error),
        }
    } else {
        "left"
    };
    if let Some(next) = next {
        next.await?;
    }
    if case["next"] != "none" {
        ctx.activity("matrix.step", json!(["after"])).await?;
    }
    if env::var("REPLAY").is_ok_and(|file| !file.is_empty()) {
        println!("result {ended} {}", case["next"].as_str().unwrap_or_default());
    }
    Ok(json!([ended, case["next"]]))
}

/// The workflow, for the worker and for a replay.
pub async fn starts(ctx: WorkflowContext, input: Value) -> Result<Value> {
    run(ctx, input[0].clone()).await
}

pub fn register(worker: &mut Worker) {
    worker.register_workflow("matrix.starts", starts);
}
