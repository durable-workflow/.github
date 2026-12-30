//! The workflow of ../../../children-v1.json: it waits for a child and is cancelled.
use std::{env, time::Duration};

use durable_workflow::{json, ActivityOptions, CancellationPolicy, ChildWorkflowOptions, Error, ParallelOperation, Result, Value, Worker, WorkflowContext};

use crate::{cancelled, once, opened};

async fn sleep(ctx: WorkflowContext, case: Value) -> Result<Value> {
    let slept = ctx.sleep(Duration::from_secs(case["seconds"].as_u64().unwrap_or_default())).await;
    if slept.as_ref().is_err_and(cancelled) {
        let _shield = ctx.cancellation_shield()?;
        ctx.activity("matrix.step", json!(["tidy"])).await?;
    }
    slept.map(|_| json!("slept"))
}

/// The child's options and input.
fn asked(case: &Value) -> (ChildWorkflowOptions, Value) {
    let own = env::var("TASK_QUEUE").unwrap_or_default();
    let idle = case["idle"].as_str().filter(|_| case["alone"] == true);
    let options = ChildWorkflowOptions::new(idle.unwrap_or(&own));
    let options = match case["policy"].as_str().unwrap_or_default() {
        "abandon" => options.cancellation_policy(CancellationPolicy::Abandon),
        "try_cancel" => options.cancellation_policy(CancellationPolicy::TryCancel),
        "wait_cancellation_completed" => options.cancellation_policy(CancellationPolicy::WaitCancellationCompleted),
        _ => options,
    };
    (options, json!([{ "seconds": case["seconds"] }]))
}

async fn body(ctx: &WorkflowContext, case: &Value) -> Result<()> {
    let (options, input) = asked(case);
    let child = || ParallelOperation::child_workflow("matrix.sleeper", options.clone(), input.clone());
    let refused = || ParallelOperation::activity_with_options("matrix.refuse", once(), json!(["member"]));
    let held = || {
        ActivityOptions::new()
            .task_queue(case["idle"].as_str().unwrap_or_default())
            .heartbeat_timeout(Duration::from_secs(5))
            .cancellation_policy(CancellationPolicy::WaitCancellationCompleted)
    };
    match case["step"].as_str().unwrap_or_default() {
        "held" => ctx.activity_with_options("matrix.step", held(), json!(["idle"])).await.map(|_| ()),
        "child" => ctx.start_child_workflow("matrix.sleeper", options, input).await.map(|_| ()),
        "group" => ctx.parallel(vec![child(), child()]).await.map(|_| ()),
        "mixed" => {
            let idle = || ActivityOptions::new().task_queue(case["idle"].as_str().unwrap_or_default());
            let members = case["members"].as_array().into_iter().flatten().map(|member| match member.as_str().unwrap_or_default() {
                "child" => child(),
                "held" => ParallelOperation::activity_with_options("matrix.step", held(), json!(["idle"])),
                "timer" => ParallelOperation::timer(Duration::from_secs(600)),
                _ => ParallelOperation::activity_with_options("matrix.step", idle(), json!(["idle"])),
            });
            ctx.parallel(members.collect()).await.map(|_| ())
        }
        "settled" => {
            let idle = ActivityOptions::new().task_queue(case["idle"].as_str().unwrap_or_default());
            ctx.parallel_settled(vec![refused(), ParallelOperation::activity_with_options("matrix.step", idle, json!(["idle"]))]).await.map(|_| ())
        }
        "any" => {
            let won = ctx.select(vec![refused(), ParallelOperation::timer(Duration::from_secs(600))]).await?;
            for other in won.remaining() {
                other.await_result().await?;
            }
            Ok(())
        }
        "race" => ctx.select(vec![child(), ParallelOperation::timer(Duration::from_secs(600))]).await.map(|_| ()),
        "started" => {
            let _child = ctx.start(ctx.start_child_workflow("matrix.sleeper", options, input));
            ctx.sleep(Duration::from_secs(600)).await
        }
        "started_before" => ctx.sleep(Duration::from_secs(600)).await,
        "fails" => {
            let failing = ParallelOperation::child_workflow("matrix.refusing", ChildWorkflowOptions::new(options.task_queue.clone()), json!([]));
            match ctx.parallel_cancel_remaining(vec![child(), failing]).await {
                Err(Error::ParallelFailed(_)) => Ok(()),
                other => other.map(|_| ()),
            }
        }
        step => Err(Error::WorkerLoop(format!("no step {step}"))),
    }
}

/// The scope's body ends, and the workflow waits outside.
async fn ended_scope(ctx: &WorkflowContext, case: &Value) -> Result<()> {
    let (options, input) = asked(case);
    let refund = |label: &str| ParallelOperation::activity("matrix.refund", json!([label, 5]));
    let started = ctx.cancellation_scope(false, |at| async move {
        let child = (case["step"] == "started").then(|| at.start(at.start_child_workflow("matrix.sleeper", options, input)));
        let activity = (case["step"] == "started_activity").then(|| at.start(at.activity("matrix.refund", json!(["1", 5]))));
        let activities = (case["step"] == "started_activities").then(|| at.start(at.parallel(vec![refund("1"), refund("2")])));
        Ok((child, activity, activities, at.current_cancellation_scope()))
    });
    let (_child, _activity, _activities, scope) = started.await?;
    ctx.sleep(Duration::from_secs(1)).await?;
    if let Some(scope) = scope.filter(|_| case["place"] == "ended_itself") {
        scope.cancel(Some("stop"))?;
    }
    ctx.sleep(Duration::from_secs(10)).await
}

pub async fn run(ctx: WorkflowContext, case: Value) -> Result<Value> {
    let place = case["place"].as_str().unwrap_or_default();
    let _child = if case["step"] == "started_before" {
        let (options, input) = asked(&case);
        Some(ctx.start(ctx.start_child_workflow("matrix.sleeper", options, input)))
    } else {
        None
    };
    let ended = if place == "run" {
        body(&ctx, &case).await
    } else if place.starts_with("ended") {
        ended_scope(&ctx, &case).await
    } else {
        let input = &case;
        ctx.cancellation_scope(place == "shielded", |scope| async move { body(&scope, input).await }).await
    };
    if let Err(error) = ended {
        if !cancelled(&error) {
            return Err(error);
        }
        if ["mixed", "settled", "any"].iter().any(|step| case["step"] == *step) || case["alone"] == true {
            ctx.activity("matrix.step", json!(["cleanup"])).await?;
            ctx.sleep(Duration::from_secs(1)).await?;
            ctx.activity("matrix.step", json!(["cleanup"])).await?;
        } else {
            let _shield = ctx.cancellation_shield()?;
            ctx.activity("matrix.step", json!(["cleanup"])).await?;
        }
        if place != "scope" {
            return Err(error);
        }
    }
    ctx.activity("matrix.step", json!(["after"])).await?;
    Ok(json!("went on"))
}

pub fn register(worker: &mut Worker) -> Result<()> {
    worker.register_workflow("matrix.sleeper", |ctx, input: Value| async move { sleep(ctx, input[0].clone()).await });
    worker.register_workflow("matrix.children", |ctx, input: Value| async move { run(ctx, input[0].clone()).await });
    worker.register_update("matrix.children", "cancel", |ctx, _| async move {
        ctx.request_scope_cancellation(&opened(&ctx, 0)?, Some("stop"))?;
        Ok(json!("asked"))
    });
    Ok(())
}
