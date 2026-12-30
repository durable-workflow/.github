//! The workflow of ../../../layers-v1.json: a cancelled scope cleans up, and then the scope around it is cancelled.
use std::{sync::Mutex, time::Duration};

use durable_workflow::{json, ActivityRetryPolicy, ConditionWaitOptions, LocalActivityOptions, ParallelOperation, Result, Value, Worker, WorkflowContext};

use crate::{cancelled, this_scope};

type Said = Mutex<Vec<Value>>;

const DAY: Duration = Duration::from_secs(600);

async fn held(at: &WorkflowContext, said: &Said, label: &str) -> Result<()> {
    let once = LocalActivityOptions::new().retry_policy(ActivityRetryPolicy::new(1));
    let done = at.local_activity_with_options("matrix.held", once, json!([label])).await?;
    said.lock().unwrap().push(done);
    Ok(())
}

/// Rust runs no local activity in a scope.
async fn step(at: &WorkflowContext, name: &str, said: &Said, label: &str) -> Result<()> {
    let done = at.activity(name, json!([label])).await?;
    said.lock().unwrap().push(done);
    Ok(())
}

async fn tidy(at: &WorkflowContext, case: &Value, said: &Said) -> Result<()> {
    let name = if case["shape"] == "" { "matrix.step" } else { "matrix.held" };
    if case["cleanup"] == "group" {
        let one = |label: &str| ParallelOperation::activity(name, json!([label]));
        let done = at.parallel(vec![one("1"), one("2")]).await?;
        said.lock().unwrap().extend(["1", "2"].map(|label| json!(label)).into_iter().take(done.len()));
        return Ok(());
    }
    step(at, name, said, "1").await?;
    if case["cleanup"] == "two" {
        step(at, name, said, "2").await?;
    }
    Ok(())
}

/// Waits until the scope is cancelled, and runs a local activity in a shield then.
async fn stopped(at: &WorkflowContext, said: &Said, label: &str) -> Result<()> {
    let ended = at.sleep(DAY).await;
    at.cancellation_scope(true, |shield| async move { step(&shield, "matrix.step", said, label).await }).await?;
    ended
}

async fn inner(at: &WorkflowContext, case: &Value, said: &Said) -> Result<()> {
    this_scope(at).expect("the code is in a scope").cancel(Some("stop"))?;
    let ended = if case["waits"] == "condition" {
        at.wait_condition(ConditionWaitOptions::new("never", "v1"), || Ok(false)).await.map(|_| ())
    } else {
        at.sleep(DAY).await
    };
    at.cancellation_scope(true, |shield| async move { tidy(&shield, case, said).await }).await?;
    ended
}

async fn middle(at: &WorkflowContext, case: &Value, said: &Said) -> Result<()> {
    if at.cancellation_scope(false, |at| async move { inner(&at, case, said).await }).await.is_err() {
        said.lock().unwrap().push(json!("inner"));
    }
    this_scope(at).expect("the code is in a scope").cancel(Some("stop"))?;
    stopped(at, said, "middle").await
}

async fn outer(at: &WorkflowContext, case: &Value, said: &Said) -> Result<()> {
    let ended = if case["cleanup"] == "deep" {
        at.cancellation_scope(false, |at| async move { middle(&at, case, said).await }).await
    } else {
        at.cancellation_scope(false, |at| async move { inner(&at, case, said).await }).await
    };
    match ended {
        Err(error) if cancelled(&error) => said.lock().unwrap().push(json!("cancelled")),
        ended => ended?,
    }
    if case["by"] == "workflow" {
        this_scope(at).expect("the code is in a scope").cancel(Some("stop"))?;
    }
    stopped(at, said, "outer").await
}

/// The cleanup in the only cancelled scope or in a shield without one, and then the wait for the run's cancellation.
async fn shape(ctx: &WorkflowContext, case: &Value, said: &Said) -> Result<()> {
    if case["shape"] == "alone" {
        match ctx.cancellation_scope(false, |at| async move { inner(&at, case, said).await }).await {
            Err(error) if cancelled(&error) => said.lock().unwrap().push(json!("cancelled")),
            ended => ended?,
        }
    } else if case["guard"] == true {
        let _shield = ctx.cancellation_shield()?;
        held(ctx, said, "1").await?;
        if case["cleanup"] == "two" {
            held(ctx, said, "2").await?;
        }
    } else {
        ctx.cancellation_scope(true, |shield| async move { tidy(&shield, case, said).await }).await?;
    }
    ctx.sleep(DAY).await
}

pub async fn run(ctx: WorkflowContext, case: Value) -> Result<Value> {
    let said = Mutex::new(Vec::new());
    let (input, seen) = (&case, &said);
    held(&ctx, seen, "before").await?;
    let ended = if case["shape"] == "" {
        ctx.cancellation_scope(false, |at| async move { outer(&at, input, seen).await }).await
    } else {
        shape(&ctx, input, seen).await
    };
    if let Err(error) = ended {
        if !cancelled(&error) {
            return Err(error);
        }
        if case["by"] == "client" {
            let _shield = ctx.cancellation_shield()?;
            held(&ctx, seen, "after").await?;
            return Err(error);
        }
    }
    held(&ctx, seen, "after").await?;
    let said = said.lock().unwrap().clone();
    Ok(json!(said))
}

pub fn register(worker: &mut Worker) {
    worker.register_workflow("matrix.layers", |ctx, input: Value| async move { run(ctx, input[0].clone()).await });
}
