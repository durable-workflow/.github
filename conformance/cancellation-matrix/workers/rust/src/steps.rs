//! The workflow of ../../../steps.py: steps stand before a local activity or the opening of a scope in the same task.
use std::{env, future::Future, pin::Pin, time::Duration};

use durable_workflow::{
    json, ActivityOptions, ChildWorkflowOptions, ConditionWaitOptions, Error, ParallelOperation, Result, SearchAttributeUpdate, SelectionResult, Value, Worker,
    WorkflowContext, WorkflowStreamAppendItem,
};

use crate::{cancelled, once, opened, this_scope};

type Step = Pin<Box<dyn Future<Output = Result<()>> + Send>>;

fn child_options() -> ChildWorkflowOptions {
    ChildWorkflowOptions::new(env::var("TASK_QUEUE").unwrap_or_default())
}

async fn left_open(at: &WorkflowContext, idle: &Value) -> Result<SelectionResult> {
    let idle = ActivityOptions::new().task_queue(idle.as_str().unwrap_or_default()).start_to_close_timeout(Duration::from_secs(600));
    at.select(vec![ParallelOperation::activity_with_options("matrix.step", idle, json!(["idle"])), ParallelOperation::timer(Duration::from_secs(1))]).await
}

async fn await_the_loser(ctx: WorkflowContext, case: Value) -> Result<Value> {
    let input = &case;
    let (scope, race) = ctx
        .cancellation_scope(false, |at| async move {
            let members = if input["loser"] == "signal" {
                vec![ParallelOperation::signal("go"), ParallelOperation::signal("other")]
            } else {
                vec![ParallelOperation::timer(Duration::from_secs(1)), ParallelOperation::condition(ConditionWaitOptions::new("other", "v1"), || Ok(false))]
            };
            Ok((this_scope(&at), at.select(members).await?))
        })
        .await?;
    let mut said = vec![json!(["go", "other"][race.index])];
    if case["cancels"] == "own" {
        scope.ok_or_else(|| Error::WorkerLoop("the code isn't in a scope".into()))?.cancel(Some("stop"))?;
    }
    said.push(json!(match race.handles[1].await_result().await {
        Ok(_) => "ended",
        Err(Error::DurableOperationCancelled(_)) => "stopped",
        Err(error) if cancelled(&error) => "stopped",
        Err(error) => return Err(error),
    }));
    ctx.sleep(Duration::from_secs(3)).await?;
    said.push(ctx.activity("matrix.step", json!(["after"])).await?);
    Ok(json!(said))
}

async fn go_on_after_the_failure(ctx: &WorkflowContext, case: &Value) -> Result<Value> {
    let idle = ActivityOptions::new().task_queue(case["idle"].as_str().unwrap_or_default()).start_to_close_timeout(Duration::from_secs(600));
    let members = vec![
        ParallelOperation::activity_with_options("matrix.refuse", once(), json!(["member"])),
        ParallelOperation::activity_with_options("matrix.step", idle, json!(["open"])),
    ];
    match ctx.parallel(members).await {
        Ok(_) | Err(Error::ActivityFailed(_)) => {}
        Err(error) => return Err(error),
    }
    Ok(json!([ctx.activity("matrix.step", json!(["after"])).await?]))
}

pub async fn run(ctx: WorkflowContext, case: Value) -> Result<Value> {
    if !case["failed"].is_null() {
        let outcome = go_on_after_the_failure(&ctx, &case).await;
        if outcome.as_ref().is_err_and(cancelled) {
            ctx.activity("matrix.cleanup", json!(["tidy"])).await?;
        }
        return outcome;
    }
    if !case["order"].is_null() {
        let timer = ctx.start(ctx.sleep(Duration::from_secs(5)));
        if case["order"] == "external_signal" {
            ctx.signal_external_workflow("nobody", "arrive", json!([])).await?;
        } else if ctx.call_nexus_service("nowhere", "matrix", "step", json!([])).await.is_ok() {
            return Err(Error::WorkerLoop("there is no such service".into()));
        }
        let seen = ctx.signals("go")?.len().to_string();
        timer.await?;
        return Ok(json!([seen]));
    }
    if !case["loser"].is_null() {
        return await_the_loser(ctx, case).await;
    }
    let (mut said, mut started): (Vec<Value>, Vec<Step>) = (Vec::new(), Vec::new());
    let idle = &case["idle"];
    let earlier = ctx
        .cancellation_scope(false, |at| async move {
            left_open(&at, idle).await?;
            this_scope(&at).ok_or_else(|| Error::WorkerLoop("the code isn't in a scope".into()))
        })
        .await?;
    let race = left_open(&ctx, idle).await?;
    if case["wakes"] == "timer" {
        ctx.sleep(Duration::from_secs(1)).await?;
    } else {
        let there = ctx.clone();
        let is_open = move || Ok(!there.signals("go")?.is_empty() || there.update_count("cancel")? > 0);
        let options = ConditionWaitOptions::new("go", "v1");
        if case["against"] == "child" {
            let sleeper = ParallelOperation::child_workflow("matrix.sleeper", child_options(), json!([{ "seconds": 3 }]));
            ctx.select(vec![ParallelOperation::condition(options, is_open.clone()), sleeper]).await?;
        } else {
            ctx.wait_condition(options.timeout(Duration::from_secs(3)), is_open.clone()).await?;
        }
        said.push(json!(if is_open()? { "met" } else { "late" }));
    }
    for (nth, step) in case["steps"].as_array().into_iter().flatten().enumerate() {
        match step.as_str().unwrap_or_default() {
            "activity" => {
                let call = ctx.start(ctx.activity("matrix.step", json!(["step"])));
                started.push(Box::pin(async move { call.await.map(|_| ()) }));
            }
            "timer" => started.push(Box::pin(ctx.start(ctx.sleep(Duration::from_secs(1))))),
            "child" => {
                let call = ctx.start(ctx.start_child_workflow("matrix.child", child_options(), json!([])));
                started.push(Box::pin(async move { call.await.map(|_| ()) }));
            }
            "child_start" => ctx.start_child_workflow("matrix.child", child_options(), json!([])).await.map(|_| ())?,
            "external_signal" => {
                let call = ctx.start(ctx.signal_external_workflow("nobody", "arrive", json!([])));
                started.push(Box::pin(async move { call.await.map(|_| ()) }));
            }
            "service_call" => {
                let call = ctx.start(ctx.call_nexus_service("nowhere", "matrix", "step", json!([])));
                started.push(Box::pin(async move { call.await.map(|_| ()).or(Ok(())) }));
            }
            "scope_cancel" if case["wakes"] == "update" => {}
            "scope_cancel" => earlier.cancel(Some("stop"))?,
            "loser_cancel" => race.handles[0].cancel().await?,
            "memo" => ctx.upsert_memo(json!({ "matrix": nth }))?,
            "search_attribute" => ctx.upsert_search_attributes(SearchAttributeUpdate::new().keyword("MatrixStep", nth.to_string())?)?,
            "side_effect" => ctx.side_effect(|| json!("effect")).map(|_| ())?,
            "version" => ctx.get_version(format!("matrix-{nth}"), 1, 1).map(|_| ())?,
            "stream" => ctx.append_workflow_stream("matrix", &[WorkflowStreamAppendItem::new(nth)?], None)?,
            other => return Err(Error::WorkerLoop(format!("no such step: {other}"))),
        }
        said.push(step.clone());
    }
    said.push(if case["next"] == "local" {
        ctx.local_activity("matrix.held", json!(["once"])).await?
    } else {
        ctx.cancellation_scope(false, |at| async move { at.activity("matrix.step", json!(["inner"])).await }).await?
    });
    for step in started {
        step.await?;
    }
    said.push(ctx.activity("matrix.step", json!(["after"])).await?);
    Ok(json!(said))
}

pub fn register(worker: &mut Worker) -> Result<()> {
    worker.register_workflow("matrix.steps", |ctx, input: Value| async move { run(ctx, input[0].clone()).await });
    worker.declare_workflow_signals("matrix.steps", &["go", "other"])?;
    worker.register_update("matrix.steps", "cancel", |ctx, input: Value| async move {
        if input[0] == "scope" {
            ctx.request_scope_cancellation(&opened(&ctx, 0)?, Some("stop"))?;
        }
        Ok(json!("asked"))
    });
    Ok(())
}
