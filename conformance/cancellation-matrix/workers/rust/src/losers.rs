//! The workflow of ../../../losers-v1.json: it cancels one member of a race that has been decided.
use std::{env, time::Duration};

use durable_workflow::{json, ActivityOptions, ChildWorkflowOptions, ConditionWaitOptions, Error, ParallelOperation, Result, Value, Worker, WorkflowContext};

use crate::{cancelled, once, this_scope};

fn child(seconds: &Value) -> ParallelOperation {
    let seconds = seconds.as_i64().unwrap_or_default();
    let options = ChildWorkflowOptions::new(env::var("TASK_QUEUE").unwrap_or_default());
    ParallelOperation::child_workflow("matrix.late", options, json!([{ "seconds": seconds.abs(), "fails": seconds < 0 }]))
}

fn member(form: &Value) -> ParallelOperation {
    let seconds = Duration::from_secs(form["seconds"].as_u64().unwrap_or_default());
    match form["kind"].as_str().unwrap_or_default() {
        "group" => ParallelOperation::group(form["group"].as_array().into_iter().flatten().map(child).collect()),
        "child" => child(&form["seconds"]),
        "signal" => ParallelOperation::signal("never"),
        "timer" => ParallelOperation::timer(seconds),
        _ => {
            let options = ConditionWaitOptions::new("never", "v1");
            ParallelOperation::condition(if seconds.is_zero() { options } else { options.timeout(seconds) }, || Ok(false))
        }
    }
}

/// A group whose first member has failed, in a scope that the workflow then cancels.
async fn failed_group(ctx: WorkflowContext, case: &Value) -> Result<Value> {
    let idle = ActivityOptions::new().task_queue(case["idle"].as_str().unwrap_or_default());
    let members = if case["open"] == "child" {
        vec![child(&json!(-1)), child(&json!(60))]
    } else {
        vec![ParallelOperation::activity_with_options("matrix.refuse", once(), json!(["member"])), ParallelOperation::activity_with_options("matrix.step", idle, json!(["idle"]))]
    };
    let left = ctx
        .cancellation_scope(false, |at| async move {
            let scope = this_scope(&at).ok_or_else(|| Error::WorkerLoop("the code isn't in a scope".into()))?;
            if let Err(error) = at.parallel(members).await {
                println!("failed {error}");
            }
            if case["leaves"] == false {
                scope.cancel(Some("stop"))?;
                at.sleep(Duration::from_secs(1)).await?;
            }
            Ok(scope)
        })
        .await;
    match left {
        Ok(scope) => scope.cancel(Some("stop"))?,
        Err(error) if cancelled(&error) => {}
        Err(error) => return Err(error),
    }
    ctx.sleep(Duration::from_secs(4)).await?;
    ctx.activity("matrix.step", json!(["after"])).await?;
    Ok(json!("stopped"))
}

pub async fn run(ctx: WorkflowContext, case: Value) -> Result<Value> {
    if case["by"] == "failed_group" {
        return failed_group(ctx, &case).await;
    }
    let members = || case["members"].as_array().into_iter().flatten().map(member).collect();
    let which = case["cancels"].as_u64().unwrap_or_default() as usize;
    let mut said = "taken";
    let race = if case["by"] == "scope" {
        let (scope, race) = ctx.cancellation_scope(false, |at| async move { Ok((this_scope(&at), at.select(members()).await?)) }).await?;
        ctx.sleep(Duration::from_secs(4)).await?;
        scope.ok_or_else(|| Error::WorkerLoop("the code isn't in a scope".into()))?.cancel(Some("stop"))?;
        match race.handles[which].await_result().await {
            Err(error) if !cancelled(&error) => return Err(error),
            _ => {}
        }
        race
    } else {
        let race = ctx.select(members()).await?;
        if case["by"] == "run" {
            return race.handles[which].await_result().await.map(|value| json!(format!("{value:?}")));
        }
        ctx.sleep(Duration::from_secs(case["pause"].as_u64().unwrap_or_default())).await?;
        if let Err(error) = race.handles[which].cancel().await {
            if case["by"] == "uncaught" {
                return Err(error);
            }
            println!("refused {error}");
            said = "refused";
        }
        race
    };
    ctx.sleep(Duration::from_secs(1)).await?;
    ctx.activity("matrix.step", json!(["after"])).await?;
    Ok(json!(format!("{} {said}", race.index)))
}

pub fn register(worker: &mut Worker) -> Result<()> {
    worker.register_workflow("matrix.losers", |ctx, input: Value| async move { run(ctx, input[0].clone()).await });
    worker.register_workflow("matrix.late", |ctx, input: Value| async move {
        ctx.sleep(Duration::from_secs(input[0]["seconds"].as_u64().unwrap_or_default())).await?;
        if input[0]["fails"] == true { Err(Error::WorkerLoop("late".into())) } else { Ok(json!("late")) }
    });
    crate::signals::declare(worker, "matrix.losers", &["never"])?;
    Ok(())
}
