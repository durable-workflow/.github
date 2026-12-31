//! The workflow of ../../../reports-v1.json: activities whose reports are large.
use std::{env, time::Duration};

use durable_workflow::{json, ActivityError, ActivityRetryPolicy, ChildWorkflowOptions, Error, LocalActivityOptions, ParallelOperation, Value, Worker, WorkflowStreamAppendItem};
use serde::{Deserialize, Serialize};

#[derive(Deserialize, Serialize)]
struct Step {
    local: bool,
    step: String,
    bytes: usize,
    beats: usize,
    #[serde(default)]
    ticks: usize,
    fails: bool,
    within: String,
    #[serde(default)]
    calls: usize,
    takes: usize,
    #[serde(default)]
    text: String,
    #[serde(default)]
    retry: Option<Retry>,
}

#[derive(Clone, Deserialize, Serialize)]
struct Retry {
    attempts: u32,
    waits: Vec<u64>,
    #[serde(rename = "final")]
    ends: Vec<String>,
}

#[derive(Default, Deserialize, Serialize)]
struct Case {
    plan: Vec<Step>,
    waits: u64,
    returns: usize,
    beside: u64,
    text: String,
}

pub fn register(worker: &mut Worker) {
    worker.register_typed_workflow("matrix.reports", |ctx, case: Case| async move {
        if case.waits > 0 {
            ctx.sleep(Duration::from_secs(case.waits)).await?;
        }
        if case.beside > 0 {
            ctx.select(vec![ParallelOperation::activity("matrix.step", json!(["first"])), ParallelOperation::timer(Duration::from_secs(case.beside))]).await?;
        }
        for (number, mut step) in case.plan.into_iter().enumerate() {
            step.text = "x".repeat(step.takes);
            let (local, within, calls, retry) = (step.local, step.within.clone(), step.calls, step.retry.clone());
            let (kind, large) = (step.step.clone(), "x".repeat(step.bytes));
            let next = |text| (Case { text, ..Case::default() },);
            let input = ((number, step),);
            let ended = match within.as_str() {
                _ if kind == "side_effect" => ctx.side_effect(|| large).map(Value::String),
                _ if kind == "stream" => ctx.append_workflow_stream("output", &[WorkflowStreamAppendItem::new(large)?], None).map(|_| Value::Null),
                _ if kind == "timer" => ctx.sleep(Duration::from_secs(5)).await.map(|_| Value::Null),
                _ if kind == "child" => ctx.start_child_workflow("matrix.reports", ChildWorkflowOptions::new(env::var("TASK_QUEUE").unwrap_or_default()), next(large)).await.map(|_| Value::Null),
                _ if kind == "continue" => return ctx.continue_as_new(next(large)).map(|_| String::new()),
                "scope" if !local => ctx.cancellation_scope(false, |at| async move { at.activity("matrix.heavy", input).await }).await,
                _ if retry.is_some() => {
                    let retry = retry.expect("it was just checked");
                    let policy = ActivityRetryPolicy::new(retry.attempts).backoff_intervals(retry.waits.into_iter().map(Duration::from_secs)).non_retryable_error_types(retry.ends);
                    ctx.local_activity_with_options("matrix.heavy", LocalActivityOptions::new().retry_policy(policy), input).await
                }
                _ if !local => ctx.activity("matrix.heavy", input).await,
                "group" => {
                    let input = json!(input);
                    let members: Vec<_> = (0..calls.max(1)).map(|_| ctx.start(ctx.local_activity("matrix.heavy", input.clone()))).collect();
                    if calls == 0 {
                        ctx.sleep(Duration::from_secs(1)).await?;
                    }
                    for member in members {
                        member.await?;
                    }
                    Ok(Value::Null)
                }
                "scope" => ctx.cancellation_scope(false, |at| async move { at.local_activity("matrix.heavy", input).await }).await,
                _ => ctx.local_activity("matrix.heavy", input).await,
            };
            match ended {
                Ok(_) => {}
                Err(Error::ActivityFailed(failure)) => println!("report caught {number} {:?}", failure.exception_type),
                Err(error) => return Err(error),
            }
        }
        Ok("done".to_string() + &"x".repeat(case.returns))
    });
    worker.register_update("matrix.reports", "answer", |_, input| async move { Ok(json!("x".repeat(input[0]["bytes"].as_u64().unwrap_or_default() as usize))) });
    worker.register_query("matrix.reports", "told", |_, input| async move { Ok(json!("x".repeat(input[0]["bytes"].as_u64().unwrap_or_default() as usize))) });
    worker.register_typed_activity("matrix.heavy", |ctx, (number, step): (usize, Step)| async move {
        println!("report activity {number}");
        for _ in 0..step.beats {
            let _ = ctx.heartbeat("x".repeat(100_000)).await;
        }
        for at in 0..step.ticks {
            ctx.heartbeat(at).await?;
        }
        if step.fails {
            return Err(ActivityError::new("matrix.broken", "it broke").non_retryable(true).into());
        }
        Ok("x".repeat(step.bytes))
    });
}
