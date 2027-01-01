//! The workflow of ../../../outside-v1.json: it awaits a step in a cancelled scope that the step wasn't started in.
use std::{env, future::Future, pin::Pin, sync::Mutex, time::Duration};

use durable_workflow::{json, ChildWorkflowOptions, DurableOperationHandle, Error, ParallelOperation, Result, Value, Worker, WorkflowContext};

use crate::{cancelled, opened, this_scope};

type Said = Mutex<Vec<&'static str>>;

async fn start(at: &WorkflowContext, case: &Value) -> Result<DurableOperationHandle> {
    let options = ChildWorkflowOptions::new(env::var("TASK_QUEUE").unwrap_or_default());
    let child = ParallelOperation::child_workflow("matrix.sleeper", options, json!([{ "seconds": case["seconds"] }]));
    let race = at.select(vec![child, ParallelOperation::timer(Duration::from_secs(1))]).await?;
    Ok(race.handles[0].clone())
}

async fn see(step: &DurableOperationHandle, said: &Said) -> Result<()> {
    note(step.await_result().await.map(drop), said)
}

fn note(outcome: Result<()>, said: &Said) -> Result<()> {
    let how = match outcome {
        Ok(()) => "ended",
        Err(error) if cancelled(&error) => "cancelled",
        Err(error) => return Err(error),
    };
    said.lock().unwrap().push(how);
    Ok(())
}

async fn shielded<F, Fut>(ctx: &WorkflowContext, case: &Value, body: F) -> Result<()>
where
    F: FnOnce(WorkflowContext) -> Fut,
    Fut: Future<Output = Result<()>>,
{
    if case["within"] == "scope" {
        return ctx.cancellation_scope(true, body).await;
    }
    let _shield = ctx.cancellation_shield()?;
    body(ctx.clone()).await
}

/// The cancelled scope. Without a step, it starts one of its own.
async fn only(at: &WorkflowContext, case: &Value, step: Option<DurableOperationHandle>, said: &Said) -> Result<DurableOperationHandle> {
    at.cancellation_scope(false, |inner| async move {
        let step = match step {
            Some(step) => step,
            None => start(&inner, case).await?,
        };
        if case["by"] == "workflow" {
            this_scope(&inner).ok_or_else(|| Error::WorkerLoop("the code isn't in a scope".into()))?.cancel(Some("stop"))?;
        }
        see(&step, said).await?;
        let _shield = inner.cancellation_shield()?;
        see(&step, said).await?;
        Ok(step)
    })
    .await
}

async fn after(at: &WorkflowContext, step: &DurableOperationHandle, said: &Said) -> Result<()> {
    see(step, said).await?;
    let label = said.lock().unwrap().join(",");
    at.activity("matrix.step", json!([label])).await.map(|_| ())
}

async fn body(at: &WorkflowContext, case: &Value, said: &Said) -> Result<()> {
    let early = if case["from"] == "run" { Some(start(at, case).await?) } else { None };
    if case["run"] != "" {
        at.sleep(Duration::from_secs(3)).await?;
    }
    let step = if case["from"] == "around" {
        at.cancellation_scope(false, |outer| async move {
            let step = start(&outer, case).await?;
            only(&outer, case, Some(step), said).await
        })
        .await?
    } else {
        only(at, case, early, said).await?
    };
    after(at, &step, said).await
}

/// A step of any kind. A started call can be awaited only once.
async fn begin(at: &WorkflowContext, case: &Value) -> Result<Pin<Box<dyn Future<Output = Result<()>> + Send>>> {
    Ok(match case["step"].as_str().unwrap_or_default() {
        "activity" => {
            let step = at.start(at.activity("matrix.work", json!(["work"])));
            Box::pin(async { step.await.map(drop) })
        }
        "timer" => Box::pin(at.start(at.sleep(Duration::from_secs(case["seconds"].as_u64().unwrap_or_default())))),
        "child" => {
            let options = ChildWorkflowOptions::new(env::var("TASK_QUEUE").unwrap_or_default());
            let step = at.start(at.start_child_workflow("matrix.sleeper", options, json!([{ "seconds": case["seconds"] }])));
            Box::pin(async { step.await.map(drop) })
        }
        _ => {
            let loser = start(at, case).await?;
            Box::pin(async move { loser.await_result().await.map(drop) })
        }
    })
}

/// A shielded scope that nobody cancels: what comes from outside waits until it has ended.
async fn held(at: &WorkflowContext, case: &Value, said: &Said) -> Result<()> {
    let step = begin(at, case).await?;
    if case["by"] == "around" {
        this_scope(at).ok_or_else(|| Error::WorkerLoop("the code isn't in a scope".into()))?.cancel(Some("stop"))?;
    }
    at.cancellation_scope(true, |inner| async move {
        inner.sleep(Duration::from_secs(3)).await?;
        note(step.await, said)?;
        let label = said.lock().unwrap().join(",");
        inner.activity("matrix.step", json!([label])).await.map(|_| ())
    })
    .await?;
    at.sleep(Duration::from_secs(600)).await
}

pub async fn run(ctx: WorkflowContext, case: Value) -> Result<Value> {
    let (said, input) = (Said::default(), &case);
    let seen = &said;
    match case["run"].as_str().unwrap_or_default() {
        "" if case["by"] == "around" => match ctx.cancellation_scope(false, |outer| async move { held(&outer, input, seen).await }).await {
            Err(error) if cancelled(&error) => {}
            other => return Err(other.err().unwrap_or_else(|| Error::WorkerLoop("the scope wasn't cancelled".into()))),
        },
        "shielded" => held(&ctx, input, seen).await?,
        "" => body(&ctx, input, seen).await?,
        "first" => {
            let step = start(&ctx, input).await?;
            shielded(&ctx, input, |at| async move { at.sleep(Duration::from_secs(3)).await }).await?;
            only(&ctx, input, Some(step.clone()), seen).await?;
            shielded(&ctx, input, |at| async move { after(&at, &step, seen).await }).await?;
        }
        "held" => {
            shielded(&ctx, input, |at| async move { body(&at, input, seen).await }).await?;
            ctx.sleep(Duration::from_secs(600)).await?;
        }
        _ => {
            if let Err(stopped) = ctx.sleep(Duration::from_secs(600)).await {
                if cancelled(&stopped) {
                    shielded(&ctx, input, |at| async move { body(&at, input, seen).await }).await?;
                }
                return Err(stopped);
            }
        }
    }
    Ok(Value::Null)
}

pub fn register(worker: &mut Worker) {
    worker.register_workflow("matrix.outside", |ctx, input: Value| async move { run(ctx, input[0].clone()).await });
    worker.register_update("matrix.outside", "cancel", |ctx, _| async move {
        ctx.request_scope_cancellation(&opened(&ctx, 0)?, Some("stop"))?;
        Ok(json!("asked"))
    });
}
