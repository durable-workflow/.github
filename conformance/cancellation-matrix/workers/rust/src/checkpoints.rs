//! The workflow of ../../../checkpoints-v1.json: one task records twice from the same step.
use std::{sync::Mutex, time::Duration};

use durable_workflow::{json, ActivityOptions, ParallelOperation, ConditionWaitOptions, Error, Result, SearchAttributeUpdate, Value, Worker, WorkflowContext};

use crate::{cancelled, opened, this_scope};

pub async fn run(ctx: WorkflowContext, case: Value) -> Result<Value> {
    let said = Mutex::new(Vec::new());
    let (input, seen) = (&case, &said);
    let say = |what: &str| seen.lock().unwrap().push(what.to_string());
    if case["by"] == "own" {
        ctx.sleep(Duration::from_secs(1)).await?;
    }
    let first = ctx.cancellation_scope(false, |at| async move {
        if input["by"] == "own" {
            let scope = this_scope(&at).ok_or_else(|| Error::WorkerLoop("the code isn't in a scope".into()))?;
            scope.cancel(Some("stop"))?;
        }
        if input["by"] == "signal" || input["by"] == "ended" {
            let idle = ActivityOptions::new().task_queue(input["idle"].as_str().unwrap_or_default());
            let open = at.start(at.activity_with_options("matrix.step", idle, json!(["idle"])));
            at.cancellation_scope(true, |shield| async move {
                let there = shield.clone();
                shield.wait_condition(ConditionWaitOptions::new("go", "v1"), move || Ok(!there.signals("go")?.is_empty())).await.map(|_| ())
            })
            .await?;
            seen.lock().unwrap().push("met".into());
            open.await?;
            if input["by"] == "ended" {
                return Ok(());
            }
        }
        if input["by"] == "group" {
            let there = at.clone();
            let go = ParallelOperation::condition(ConditionWaitOptions::new("go", "v1"), move || Ok(!there.signals("go")?.is_empty()));
            at.parallel(vec![go, ParallelOperation::timer(Duration::from_secs(600))]).await?;
        }
        at.sleep(Duration::from_secs(600)).await
    });
    let ended = if case["by"] == "killed" {
        let there = ctx.clone();
        ctx.wait_condition(ConditionWaitOptions::new("go", "v1"), move || Ok(!there.signals("go")?.is_empty())).await.map(|_| ())
    } else if case["by"] == "refused" {
        Ok(())
    } else {
        first.await
    };
    match ended {
        Err(error) if cancelled(&error) => say("cancelled"),
        ended => ended?,
    }
    let step = case["step"].as_str().unwrap_or_default();
    match step {
        "effect" => {
            ctx.side_effect(|| "effect".to_string())?;
        }
        "condition" => {
            ctx.wait_condition(ConditionWaitOptions::new("already", "v1"), || Ok(true)).await?;
        }
        "none" => {}
        _ => {
            ctx.local_activity("matrix.held", json!(["once"])).await?;
        }
    }
    if case["by"] == "refused" {
        let count = SearchAttributeUpdate::new();
        let wrong = std::env::var("AFTER").is_ok_and(|name| !name.is_empty());
        ctx.upsert_search_attributes(if wrong { count.keyword("MatrixCount", "many") } else { count.int("MatrixCount", 3) }?)?;
    }
    say(step);
    ctx.cancellation_scope(case["then"] == "shield", |at| async move { at.activity("matrix.step", json!(["inner"])).await }).await?;
    say("inner");
    let said = said.lock().unwrap().clone();
    Ok(json!(said))
}

pub fn register(worker: &mut Worker) -> Result<()> {
    worker.register_workflow("matrix.checkpoints", |ctx, input: Value| async move { run(ctx, input[0].clone()).await });
    crate::signals::declare(worker, "matrix.checkpoints", &["go"])?;
    worker.register_update("matrix.checkpoints", "note", |_, _| async move { Ok(json!("noted")) });
    worker.register_update("matrix.checkpoints", "cancel", |ctx, _| async move {
        ctx.request_scope_cancellation(&opened(&ctx, 0)?, Some("stop"))?;
        Ok(json!("asked"))
    });
    Ok(())
}
