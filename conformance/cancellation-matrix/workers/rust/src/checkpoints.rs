//! The workflow of ../../../checkpoints-v1.json: one task records twice from the same step.
use std::{sync::Mutex, time::Duration};

use durable_workflow::{json, ActivityOptions, ParallelOperation, ConditionWaitOptions, Error, Result, SearchAttributeUpdate, Value, Worker, WorkflowContext};

use crate::{cancelled, opened, this_scope};

/// Two timers end in the same task, and a scope opens between their ends, with a step behind it.
async fn held(ctx: WorkflowContext, then: &str) -> Result<Value> {
    let [first, second] = [0, 1].map(|_| ctx.start(ctx.sleep(Duration::from_secs(3))));
    let step = |label: &str| ParallelOperation::activity("matrix.step", json!([label]));
    first.await?;
    let scope = ctx.open_cancellation_scope(false).await?;
    let _inner = scope.context().start(scope.context().sleep(Duration::from_secs(1)));
    match then {
        "race" => {
            let race = ctx.start(ctx.select(vec![step("work"), ParallelOperation::timer(Duration::from_secs(60))]));
            second.await?;
            race.await?;
        }
        "group" => {
            let group = ctx.start(ctx.parallel(vec![step("work"), step("beside")]));
            second.await?;
            group.await?;
        }
        _ => {
            let work = ctx.start(ctx.activity("matrix.step", json!(["work"])));
            second.await?;
            work.await?;
        }
    }
    Ok(json!(["held"]))
}

pub async fn run(ctx: WorkflowContext, case: Value) -> Result<Value> {
    if case["by"] == "held" {
        return held(ctx, case["then"].as_str().unwrap_or_default()).await;
    }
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
        if input["by"] == "asked" || input["by"] == "corrected" {
            let scope = this_scope(&at).ok_or_else(|| Error::WorkerLoop("the code isn't in a scope".into()))?;
            at.sleep(Duration::from_secs(3)).await?;
            return scope.cancel(Some("stop"));
        }
        if input["by"] == "each" {
            at.cancellation_scope(false, |inner| async move {
                let scope = this_scope(&inner).ok_or_else(|| Error::WorkerLoop("the code isn't in a scope".into()))?;
                inner.sleep(Duration::from_secs(3)).await?;
                scope.cancel(Some("stop"))
            })
            .await?;
        }
        if input["by"] == "both" {
            at.cancellation_scope(false, |inner| async move { inner.sleep(Duration::from_secs(600)).await }).await?;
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
    } else if case["by"] == "refused" || case["by"] == "undeclared" {
        Ok(())
    } else {
        first.await
    };
    match ended {
        Err(error) if cancelled(&error) && case["by"] != "asked" && case["by"] != "each" && case["by"] != "corrected" => say("cancelled"),
        Err(error) if cancelled(&error) => {}
        ended => ended?,
    }
    let attributes = || {
        let count = SearchAttributeUpdate::new();
        let wrong = std::env::var("AFTER").is_ok_and(|name| !name.is_empty());
        ctx.upsert_search_attributes(match case["wrong"].as_str() {
            _ if !wrong => count.int("MatrixCount", 3),
            Some("length") => count.string("MatrixNote", "x".repeat(2049)),
            Some("name") => count.int("Matrix.Count", 3),
            _ => count.keyword("MatrixCount", "many"),
        }?)
    };
    if case["by"] == "refused" && case["early"] == true {
        attributes()?;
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
        "mixed" => {
            let timer = ctx.start(ctx.sleep(Duration::from_secs(1)));
            ctx.start(ctx.local_activity("matrix.held", json!(["once"]))).await?;
            timer.await?;
        }
        "locals" => {
            let members = ["once", "again"].map(|label| ctx.start(ctx.local_activity("matrix.held", json!([label]))));
            for member in members {
                member.await?;
            }
        }
        _ => {
            ctx.local_activity("matrix.held", json!(["once"])).await?;
        }
    }
    if case["by"] == "refused" && case["early"] != true {
        attributes()?;
    }
    if case["by"] == "undeclared" {
        ctx.wait_signal("release").await?;
    }
    say(step);
    if case["by"] == "corrected" && std::env::var("AFTER").map_or(true, |name| name.is_empty()) {
        ctx.activity("matrix.step", json!(["inner"])).await?;
        say("inner");
        let said = said.lock().unwrap().clone();
        return Ok(json!(said));
    }
    ctx.cancellation_scope(case["then"] == "shield", |at| async move { at.activity("matrix.step", json!(["inner"])).await }).await?;
    say("inner");
    let said = said.lock().unwrap().clone();
    Ok(json!(said))
}

pub fn register(worker: &mut Worker) -> Result<()> {
    worker.register_workflow("matrix.checkpoints", |ctx, input: Value| async move { run(ctx, input[0].clone()).await });
    let old = std::env::var("AFTER").is_ok_and(|name| !name.is_empty());
    crate::signals::declare(worker, "matrix.checkpoints", if old { &["go"] } else { &["go", "release"] })?;
    worker.register_update("matrix.checkpoints", "note", |_, _| async move { Ok(json!("noted")) });
    worker.register_update("matrix.checkpoints", "cancel", |ctx, _| async move {
        if ctx.workflow_input()[0]["by"] == "both" {
            ctx.request_scope_cancellation(&opened(&ctx, 1)?, Some("stop"))?;
        }
        ctx.request_scope_cancellation(&opened(&ctx, 0)?, Some("stop"))?;
        Ok(json!("asked"))
    });
    Ok(())
}
