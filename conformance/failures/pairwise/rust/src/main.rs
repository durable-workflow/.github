use durable_workflow::{
    decode_payload, json, ActivityError, ActivityOptions, ActivityRetryPolicy, AvroValue, Client,
    Error, PayloadEnvelope, Result, Worker, WorkflowContext, WorkflowResultOptions, SDK_VERSION,
};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::env;
use std::time::Duration;
use tokio::fs;
use tokio::signal::unix::{signal, SignalKind};

const WORKFLOW: &str = "conformance.failure.workflow";
const ACTIVITY: &str = "conformance.failure.activity";

#[derive(Deserialize, Serialize)]
struct Request {
    activity_queue: String,
}

#[derive(Debug)]
struct PostingError(Box<dyn std::error::Error + Send + Sync>);

impl std::fmt::Display for PostingError {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        formatter.write_str("Failed to check ledger")
    }
}

impl std::error::Error for PostingError {
    fn source(&self) -> Option<&(dyn std::error::Error + 'static)> {
        Some(self.0.as_ref())
    }
}

fn application_error() -> Error {
    let inner = ActivityError::new("ledger.period_closed", "The ledger period is closed")
        .non_retryable(true)
        .with_details(AvroValue::Long(7));
    let outer = ActivityError::new("billing.invoice_error", "The invoice could not be posted")
        .with_source(Box::new(PostingError(Box::new(inner))));
    Error::activity_handler(Box::new(outer))
}

async fn workflow(ctx: WorkflowContext, request: Request) -> Result<Value> {
    let options = ActivityOptions::new()
        .task_queue(request.activity_queue)
        .retry_policy(ActivityRetryPolicy::new(2).backoff_intervals([Duration::ZERO]));
    let failure = match ctx.activity_with_options(ACTIVITY, options, json!([{}])).await {
        Err(Error::ActivityFailed(failure)) => failure,
        Err(other) => return Err(other),
        Ok(_) => return Err(Error::WorkerLoop("expected application failure".into())),
    };
    let details = failure
        .exception
        .as_ref()
        .and_then(|value| value.get("details"))
        .ok_or_else(|| Error::Codec("activity failure details are missing".into()))?;
    let envelope: PayloadEnvelope =
        serde_json::from_value(details.clone()).map_err(|error| Error::Codec(error.to_string()))?;
    Ok(json!({
        "exception_type": failure.exception_type,
        "message": failure.message,
        "non_retryable": failure.non_retryable,
        "details_value": decode_payload::<i64>(&envelope)?,
    }))
}

fn installed_identity() -> Result<Value> {
    let lock = include_str!("../Cargo.lock");
    let entry = lock
        .split("[[package]]\n")
        .find(|entry| entry.starts_with("name = \"durable-workflow\"\n"))
        .ok_or_else(|| Error::Codec("missing durable-workflow lock entry".into()))?;
    let checksum = entry
        .lines()
        .find_map(|line| line.strip_prefix("checksum = \""))
        .and_then(|value| value.strip_suffix('"'))
        .ok_or_else(|| Error::Codec("expected a checksummed crates.io SDK in Cargo.lock".into()))?;
    let version = SDK_VERSION
        .strip_prefix("durable-workflow-rust/")
        .ok_or_else(|| Error::Codec("missing linked SDK version".into()))?;
    Ok(json!({"version": version, "checksum": checksum}))
}

#[tokio::main(flavor = "multi_thread", worker_threads = 2)]
async fn main() -> Result<()> {
    let args: Vec<_> = env::args().skip(1).collect();
    if args == ["identity"] {
        println!("{}", installed_identity()?);
        return Ok(());
    }
    let endpoint = env::var("DW_REPLAY_ENDPOINT").expect("isolated Native origin");
    let token_file = env::var("DW_REPLAY_TOKEN_FILE").expect("isolated token file");
    let token = fs::read_to_string(token_file).await.expect("isolated token");
    let client = Client::builder(endpoint).token(Some(token)).build()?;
    let result = match args.as_slice() {
        [verb, role, queue] if verb == "worker" => {
            let mut worker = Worker::new(client, queue).poll_timeout(Duration::from_secs(1));
            match role.as_str() {
                "activity" => worker.register_activity(ACTIVITY, |_, _| async {
                    Err(application_error())
                }),
                "workflow" => worker.register_typed_workflow(WORKFLOW, workflow),
                _ => return Err(Error::WorkerLoop("unknown worker role".into())),
            };
            let mut shutdown = signal(SignalKind::terminate()).expect("install SIGTERM handler");
            return worker
                .run_until(async move {
                    shutdown.recv().await;
                })
                .await;
        }
        [verb, workflow_queue, activity_queue, workflow_id] if verb == "run" => {
            let request = Request { activity_queue: activity_queue.clone() };
            let handle = client.start_workflow(WORKFLOW, workflow_queue, workflow_id, request).await?;
            let observed = handle
                .result_selected_run(WorkflowResultOptions::default())
                .await?;
            json!({"workflow_id": handle.workflow_id, "run_id": handle.run_id, "observed": observed})
        }
        [verb, workflow_id, run_id] if verb == "export" => {
            client.export_workflow_history(workflow_id, run_id).await?
        }
        _ => return Err(Error::WorkerLoop("unknown adapter command".into())),
    };
    println!("{result}");
    Ok(())
}
