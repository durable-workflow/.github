//! The workflow of ../../../misread-v1.json: it reads a recorded value, in the first worker with the wrong type.
use std::fmt::Display;

use durable_workflow::{json, ChildWorkflowOptions, ConditionWaitOptions, Result, Value, Worker, WorkflowContext};
use serde::de::DeserializeOwned;

const EXACT: i64 = 9007199254740993; // 2^53 + 1

async fn read<T: DeserializeOwned + Display>(ctx: &WorkflowContext, reads: &str) -> Result<String> {
    Ok(match reads {
        "activity" => ctx.activity_typed::<_, T>("matrix.number", json!([])).await?.to_string(),
        "child" => ctx.start_child_workflow_typed::<_, T>("matrix.misread.child", ChildWorkflowOptions::new(std::env::var("TASK_QUEUE").unwrap_or_default()), json!([])).await?.to_string(),
        "stored" => ctx.activity_typed::<_, String>("matrix.text", json!([])).await?.len().to_string(),
        _ => {
            let seen = ctx.clone();
            ctx.wait_condition(ConditionWaitOptions::new("go", "v1"), move || Ok(!seen.signals("go")?.is_empty())).await?;
            ctx.updates_as::<(T,)>("number")?[0].0.to_string()
        }
    })
}

async fn run(ctx: WorkflowContext, reads: &str) -> Result<Value> {
    let value = if std::env::var("READS").is_ok_and(|reads| reads == "wrong") { read::<String>(&ctx, reads).await } else { read::<i64>(&ctx, reads).await };
    match value {
        Ok(value) => Ok(json!(value)),
        Err(_) => ctx.activity("matrix.step", json!(["fallback"])).await,
    }
}

pub fn register(worker: &mut Worker) -> Result<()> {
    worker.register_workflow("matrix.misread", |ctx, input: Value| async move { run(ctx, input[0]["reads"].as_str().unwrap_or_default()).await });
    worker.register_workflow("matrix.misread.child", |_, _: Value| async move { Ok(json!(EXACT)) });
    worker.register_activity("matrix.number", |_, _| async move { Ok(json!(EXACT)) });
    worker.register_activity("matrix.text", |_, _| async move { Ok(json!("x".repeat(5000))) });
    worker.register_update("matrix.misread", "number", |_, input| async move { Ok(json!(input[0].to_string())) });
    crate::signals::declare(worker, "matrix.misread", &["go"])
}
