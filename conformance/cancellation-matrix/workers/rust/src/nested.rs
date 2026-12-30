//! The workflow of ../../../nested-v1.json: it awaits a step in a scope inside the one that it was started in.
use std::{env, future::Future, pin::Pin, sync::Mutex, time::Duration};

use durable_workflow::{json, ActivityOptions, ChildWorkflowOptions, Error, Result, Value, Worker, WorkflowContext};

use crate::{cancelled, opened, this_scope};

type Step = Pin<Box<dyn Future<Output = Result<()>> + Send>>;

fn start(at: &WorkflowContext, case: &Value) -> Step {
    if case["open"] == "child" {
        let options = ChildWorkflowOptions::new(env::var("TASK_QUEUE").unwrap_or_default());
        let step = at.start(at.start_child_workflow("matrix.sleeper", options, json!([{ "seconds": case["seconds"] }])));
        return Box::pin(async move { step.await.map(|_| ()) });
    }
    let idle = ActivityOptions::new().task_queue(if case["then"] == "behind" { "nobody" } else { case["idle"].as_str().unwrap_or_default() });
    let step = at.start(at.activity_with_options("matrix.step", idle, json!(["idle"])));
    Box::pin(async move { step.await.map(|_| ()) })
}

async fn wait(step: Step, said: &Mutex<Vec<String>>) -> Result<()> {
    let ended = step.await;
    match &ended {
        Ok(()) => said.lock().unwrap().push("ended".into()),
        Err(error) if cancelled(error) => said.lock().unwrap().push("stopped".into()),
        Err(_) => {}
    }
    ended
}

async fn note(name: &str, step: impl Future<Output = Result<Value>>, said: &Mutex<Vec<String>>) -> Result<()> {
    let how = match step.await {
        Ok(_) => "done",
        Err(error) if cancelled(&error) => "cancelled",
        Err(error) => return Err(error),
    };
    said.lock().unwrap().push(format!("{name} {how}"));
    Ok(())
}

async fn more(at: WorkflowContext, step: Step, case: &Value, said: &Mutex<Vec<String>>) -> Result<()> {
    if case["then"] == "behind" {
        let idle = ActivityOptions::new().task_queue(case["idle"].as_str().unwrap_or_default());
        return note("inner", at.activity_with_options("matrix.step", idle, json!(["inner"])), said).await;
    }
    match wait(step, said).await {
        Err(error) if !cancelled(&error) => return Err(error),
        _ => {}
    }
    note("inner", at.activity("matrix.step", json!(["inner"])), said).await
}

pub async fn run(ctx: WorkflowContext, case: Value) -> Result<Value> {
    let said = Mutex::new(Vec::new());
    let (input, seen) = (&case, &said);
    let left = if case["start"] == "root" {
        let step = start(&ctx, input);
        ctx.sleep(Duration::from_secs(2)).await?;
        ctx.cancellation_scope(false, |_at| wait(step, seen)).await
    } else {
        ctx.cancellation_scope(false, |at| async move {
            let step = start(&at, input);
            at.sleep(Duration::from_secs(2)).await?;
            let scope = this_scope(&at).ok_or_else(|| Error::WorkerLoop("the code isn't in a scope".into()))?;
            if input["cancels"] == true {
                scope.cancel(Some("stop"))?;
            }
            if input["then"] == "" {
                return at.cancellation_scope(false, |_inner| wait(step, seen)).await;
            }
            at.cancellation_scope(input["shield"] == true, |inner| more(inner, step, input, seen)).await?;
            if input["then"] == "behind" {
                note("behind", at.activity("matrix.step", json!(["behind"])), seen).await?;
            }
            Ok(())
        })
        .await
    };
    let left = match left {
        Ok(()) => "left",
        Err(error) if cancelled(&error) => "cancelled",
        Err(error) => return Err(error),
    };
    said.lock().unwrap().push(left.into());
    ctx.activity("matrix.step", json!(["after"])).await?;
    let said = said.lock().unwrap().clone();
    Ok(json!(said))
}

pub fn register(worker: &mut Worker) -> Result<()> {
    worker.register_workflow("matrix.nested", |ctx, input: Value| async move { run(ctx, input[0].clone()).await });
    worker.register_update("matrix.nested", "cancel", |ctx, _| async move {
        ctx.request_scope_cancellation(&opened(&ctx, 0)?, Some("stop"))?;
        Ok(json!("asked"))
    });
    Ok(())
}
