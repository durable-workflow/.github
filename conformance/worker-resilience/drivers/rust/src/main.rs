//! The Rust worker for the worker resilience check. See ../../README.md for
//! what each driver has to do.

use std::time::Duration;

use durable_workflow::{
    ActivityContext, ActivityError, ActivityOptions, Client, ConditionWaitOptions, Error, ParallelOperation, Result, StickyCacheOptions, UpdateRejection,
    Worker, WorkflowContext, WorkflowHistoryOptions, json,
};
use serde::{Deserialize, Serialize};

#[derive(Clone, Serialize, Deserialize)]
struct Plan {
    mode: String,
    seconds: u64,
    heartbeat: bool,
    start_to_close: u64,
    heartbeat_timeout: u64,
    signals: usize,
}

fn env(name: &str) -> String {
    std::env::var(name).unwrap_or_else(|_| panic!("{name} is not set"))
}

async fn run(ctx: WorkflowContext, plan: Plan) -> Result<String> {
    match plan.mode.as_str() {
        "activity" => {
            let mut options = ActivityOptions::new();
            if plan.start_to_close > 0 {
                options = options.start_to_close_timeout(Duration::from_secs(plan.start_to_close));
            }
            if plan.heartbeat_timeout > 0 {
                options = options.heartbeat_timeout(Duration::from_secs(plan.heartbeat_timeout));
            }
            ctx.activity_with_options("resilience.work", options, json!([plan])).await?;
        }
        "local" => {
            ctx.local_activity("resilience.work", json!([plan])).await?;
        }
        "cleanup" => {
            let slept = ctx.sleep(Duration::from_secs(3600)).await;
            if let Err(cancelled @ Error::CooperativeCancellationRequested(_)) = slept {
                let _shield = ctx.cancellation_shield()?;
                ctx.activity("resilience.work", json!([plan])).await?;
                return Err(cancelled);
            }
            slept?;
        }
        "signal-wait" => {
            ctx.activity("resilience.work", json!([plan])).await?;
            ctx.wait_signal("go").await?;
            ctx.activity("resilience.work", json!([plan])).await?;
        }
        "signal-race" | "signal-race-first" | "signal-race-twice" => {
            if plan.mode != "signal-race-first" {
                ctx.activity("resilience.work", json!([plan])).await?;
            }
            for _ in 0..if plan.mode == "signal-race-twice" { 2 } else { 1 } {
                let signals = ctx.clone();
                let halted = move || Ok(!signals.signals("halt")?.is_empty());
                ctx.select(vec![
                    ParallelOperation::timer(Duration::from_secs(60)),
                    ParallelOperation::condition(ConditionWaitOptions::new("halted", "v1"), halted),
                ])
                .await?;
            }
            ctx.activity("resilience.work", json!([plan])).await?;
        }
        "signal-false-in-race" => {
            let mut options = ConditionWaitOptions::new("halted", "v1");
            if plan.start_to_close > 0 {
                options = options.timeout(Duration::from_secs(plan.start_to_close));
            }
            let signals = ctx.clone();
            ctx.select(vec![
                ParallelOperation::timer(Duration::from_secs(plan.seconds)),
                ParallelOperation::condition(options, move || Ok(!signals.signals("halt")?.is_empty())),
            ])
            .await?;
        }
        "update-condition-in-race" => {
            let updates = ctx.clone();
            ctx.select(vec![
                ParallelOperation::timer(Duration::from_secs(60)),
                ParallelOperation::condition(ConditionWaitOptions::new("added", "v1"), move || Ok(!updates.updates("add")?.is_empty())),
            ])
            .await?;
        }
        "signal-count" => {
            ctx.select(vec![
                ParallelOperation::timer(Duration::from_secs(1)),
                ParallelOperation::condition(ConditionWaitOptions::new("never", "v1"), || Ok(false)),
            ])
            .await?;
            for _ in 0..10 {
                ctx.activity("resilience.work", json!([plan])).await?;
            }
            let signals = ctx.clone();
            ctx.wait_condition(ConditionWaitOptions::new("all", "v1"), move || Ok(signals.signals("go")?.len() >= plan.signals))
                .await?;
        }
        "failure-before-step" => {
            let charge = ctx.activity("resilience.work", json!([plan]));
            ctx.activity("resilience.reserve", json!([plan])).await?;
            charge.await?;
        }
        "changed-side-effect" => {
            let mut items: Vec<String> = ctx.side_effect(|| vec!["book".to_owned()])?;
            items.push("pen".to_owned());
            ctx.sleep(Duration::from_secs(5)).await?;
            if items != ["book", "pen"] {
                return Err(Error::Codec(format!("the list holds {items:?}")));
            }
        }
        _ => {}
    }
    Ok("done".to_owned())
}

/// Counts its signals. Once all are there, it starts a timer that shows in history how many it has seen.
async fn count(ctx: WorkflowContext, plan: Plan) -> Result<String> {
    let seen = ctx.clone();
    let all = move || Ok(seen.signals("go")?.len() >= plan.signals);
    ctx.wait_condition(ConditionWaitOptions::new("all", "v1"), all).await?;
    ctx.sleep(Duration::from_secs(1000 + ctx.signals("go")?.len() as u64)).await?;
    Ok("done".to_owned())
}

/// Prints the sequence of each event that the client reads.
async fn read_history(client: Client) -> Result<()> {
    let mut events = client.iter_workflow_history(env("WORKFLOW_ID"), env("RUN_ID"), WorkflowHistoryOptions::new());
    let mut sequences = Vec::new();
    while let Some(event) = events.next().await? {
        sequences.push(event.raw["sequence"].clone());
    }
    println!("history {}", json!(sequences));
    Ok(())
}

async fn work(ctx: ActivityContext, plan: Plan) -> Result<String> {
    println!("activity starts");
    if plan.heartbeat {
        ctx.heartbeat(json!({"message": "working"})).await?;
    }
    tokio::time::sleep(Duration::from_secs(plan.seconds)).await;
    println!("activity ends");
    Ok("done".to_owned())
}

async fn reserve(_ctx: ActivityContext, _plan: Plan) -> Result<String> {
    Err(ActivityError::new("SoldOut", "sold out").non_retryable(true).into())
}

#[tokio::main]
async fn main() -> Result<()> {
    tracing_subscriber::fmt().with_ansi(false).init();
    let client = Client::builder(env("SERVER_URL")).token(Some(env("TOKEN"))).build()?;
    if std::env::var("ROLE").is_ok_and(|role| role == "history") {
        return read_history(client).await;
    }
    let worker = Worker::new(client, env("TASK_QUEUE")).worker_id(env("WORKER_ID"));
    let mut worker = match std::env::var("REFUSED_LIMIT_SECONDS").ok().and_then(|limit| limit.parse().ok()) {
        Some(limit) => worker.refused_token_timeout(Duration::from_secs(limit)),
        None => worker,
    };
    if let Some(runs) = std::env::var("KEEP_RUNS").ok().and_then(|runs| runs.parse().ok()) {
        worker = worker.sticky_cache(StickyCacheOptions::new(runs))?;
    }
    worker.register_typed_workflow("resilience.run", run);
    worker.declare_workflow_signal::<Vec<durable_workflow::Value>>("resilience.run", "go")?;
    worker.declare_workflow_signal::<Vec<durable_workflow::Value>>("resilience.run", "halt")?;
    worker.register_query("resilience.run", "state", |_ctx, _input| async { Ok(json!("done")) });
    worker.register_update("resilience.run", "add", |_ctx, _input| async { Ok(json!(1)) });
    worker.register_typed_workflow("resilience.count", count);
    worker.declare_workflow_signal::<Vec<durable_workflow::Value>>("resilience.count", "go")?;
    worker.register_query("resilience.count", "received", |ctx, _input| async move { Ok(json!(ctx.signals("go").len())) });
    worker.register_update("resilience.count", "check", |ctx, _input| async move { Ok(json!(ctx.signals("go").len())) });
    worker.register_update_validator("resilience.count", "check", |ctx, input| {
        let seen = ctx.signals("go").len();
        if input[0]["received"] != json!(seen) {
            return Err(UpdateRejection::new(format!("the validator sees {seen} signals")));
        }
        Ok(())
    });
    worker.register_typed_activity("resilience.work", work);
    worker.register_typed_activity("resilience.reserve", reserve);
    // The time that it gets to stop is fixed at 25 seconds.
    worker.run_until(durable_workflow::stop_signal()).await
}
