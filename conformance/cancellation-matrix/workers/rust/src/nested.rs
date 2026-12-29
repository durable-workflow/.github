//! The workflow of ../../../nested-v1.json: it awaits a scope's step in a scope inside it.
use std::{sync::Mutex, time::Duration};

use durable_workflow::{json, ActivityOptions, Error, Result, Value, Worker, WorkflowContext};

use crate::{cancelled, this_scope};

pub async fn run(ctx: WorkflowContext, case: Value) -> Result<Value> {
    let said = Mutex::new(Vec::new());
    let say = |what: &'static str| said.lock().unwrap().push(what);
    let (input, tell) = (&case, &say);
    let left = ctx
        .cancellation_scope(false, |at| async move {
            let idle = ActivityOptions::new().task_queue(input["idle"].as_str().unwrap_or_default());
            let step = at.start(at.activity_with_options("matrix.step", idle, json!(["idle"])));
            at.sleep(Duration::from_secs(2)).await?;
            let scope = this_scope(&at).ok_or_else(|| Error::WorkerLoop("the code isn't in a scope".into()))?;
            if input["cancels"] == true {
                scope.cancel(Some("stop"))?;
            }
            at.cancellation_scope(false, |_inner| async move {
                let ended = step.await;
                match &ended {
                    Ok(_) => tell("ended"),
                    Err(error) if cancelled(error) => tell("stopped"),
                    Err(_) => {}
                }
                ended.map(|_| ())
            })
            .await
        })
        .await;
    match left {
        Ok(()) => say("left"),
        Err(error) if cancelled(&error) => say("cancelled"),
        Err(error) => return Err(error),
    }
    ctx.activity("matrix.step", json!(["after"])).await?;
    let said = said.lock().unwrap().clone();
    Ok(json!(said))
}

pub fn register(worker: &mut Worker) {
    worker.register_workflow("matrix.nested", |ctx, input: Value| async move { run(ctx, input[0].clone()).await });
}
