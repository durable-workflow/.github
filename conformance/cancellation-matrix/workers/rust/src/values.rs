//! The workflow of ../../../values.py: it sets one value, and then waits while the worker is replaced.
use std::{collections::BTreeMap, time::Duration};

use durable_workflow::{
    json, ActivityError, ActivityOptions, ActivityRetryPolicy, CancellationPolicy, ChildWorkflowOptions, ConditionWaitOptions, Error, ParallelOperation, ParallelResult, Result, SearchAttributeUpdate, Value, Worker,
    WorkflowContext,
};

const WORKFLOW: &str = "matrix.values";
const CHILD: &str = "matrix.values.child";

fn nested(kind: &str, levels: u64) -> Value {
    (0..levels).fold(Value::Null, |inner, _| if kind == "maps" { Value::Object([("k".to_string(), inner)].into_iter().collect()) } else { Value::Array(vec![inner]) })
}

fn depth(mut value: &Value) -> u64 {
    let mut levels = 0;
    while !value.is_null() {
        value = value.get("k").or_else(|| value.get(0)).unwrap_or(&Value::Null);
        levels += 1;
    }
    levels
}

fn raise(message: &Value) -> Error {
    ActivityError::new("MatrixError", message.as_str().unwrap_or_default()).into()
}

/// What the workflow sees of a failed step.
fn message(step: Result<Value>) -> Result<Value> {
    match step {
        Err(Error::ActivityFailed(failed)) => Ok(json!(failed.message)),
        Err(Error::ChildWorkflowFailed(failed)) => Ok(json!(failed.message)),
        other => other.map(|_| Value::Null),
    }
}

async fn child(ctx: &WorkflowContext, value: &Value, fails: bool) -> Result<Value> {
    let queue = std::env::var("TASK_QUEUE").unwrap_or_default();
    Ok(ctx.start_child_workflow(CHILD, ChildWorkflowOptions::new(queue), json!([value, fails])).await?.result)
}

/// Waits until the run is cancelled or its time is over, cleans up and ends as the case says.
async fn end(ctx: &WorkflowContext, given: &Value) -> Result<Value> {
    let (how, long) = (given["how"].as_str().unwrap_or_default(), Duration::from_secs(600));
    let ended = match given["where"].as_str().unwrap_or_default() {
        "root" => ctx.sleep(long).await,
        "scope" => ctx.open_cancellation_scope(false).await?.context().sleep(long).await,
        "own_scope" => {
            let scope = ctx.open_cancellation_scope(false).await?;
            scope.cancel(Some("too slow"))?;
            scope.context().sleep(long).await
        }
        _ => {
            let mut inner = given.clone();
            inner["where"] = json!("scope");
            let queue = std::env::var("TASK_QUEUE").unwrap_or_default();
            let options = ChildWorkflowOptions::new(queue).cancellation_policy(CancellationPolicy::WaitCancellationCompleted);
            let case = json!({"place": "ending", "value": inner}).to_string();
            return Ok(ctx.start_child_workflow(WORKFLOW, options, json!([case])).await?.result);
        }
    };
    let shield = ctx.cancellation_shield()?;
    // In `own_scope`, the run is cancelled meanwhile.
    let pause = if given["where"] == "own_scope" { 6 } else { 1 };
    ctx.sleep(if how == "too_late" { long } else { Duration::from_secs(pause) }).await?;
    if given["where"] == "own_scope" {
        drop(shield);
        // Here the run's cancellation arrives.
        match ctx.sleep(long).await {
            Err(Error::CooperativeCancellationRequested(_)) => {}
            other => other?,
        }
    }
    match how {
        "gives_up" => {
            let scope = ctx.open_cancellation_scope(false).await?;
            scope.cancel(Some("the refund takes too long"))?;
            scope.context().sleep(long).await?;
        }
        "throws" => return Err(raise(&json!("the refund failed"))),
        "wraps" => {
            let cause = ended.err().expect("the wait was interrupted");
            return Err(ActivityError::new("MatrixError", "the order was withdrawn").with_source(cause).into());
        }
        _ => {}
    }
    ended.map(|_| Value::Null)
}

fn children(queue: &str, results: &Value) -> ParallelOperation {
    let child = |result| ParallelOperation::child_workflow(CHILD, ChildWorkflowOptions::new(queue), json!([result, false]));
    ParallelOperation::group(results.as_array().into_iter().flatten().map(child).collect())
}

async fn set(ctx: &WorkflowContext, place: &str, value: &Value) -> Result<Value> {
    let update = SearchAttributeUpdate::new();
    let text = value.as_str().unwrap_or_default();
    Ok(match place {
        "string" | "keyword" | "keywords" | "float" => {
            let update = match place {
                "string" => update.string("MatrixText", text),
                "keyword" => update.keyword("MatrixKeyword", text),
                "keywords" => update.keyword_list("MatrixTags", value.as_array().into_iter().flatten().filter_map(Value::as_str).map(str::to_owned).collect::<Vec<_>>()),
                _ => update.float("MatrixRatio", value.as_f64().unwrap_or_default()),
            };
            match update {
                Ok(update) => ctx.upsert_search_attributes(update)?,
                Err(error) => return Ok(json!({"refused": error.to_string()})),
            }
            Value::Null
        }
        "memo" => {
            ctx.upsert_memo(BTreeMap::from([("value", value)]))?;
            Value::Null
        }
        "activity" => ctx.activity("matrix.echo", json!([value])).await?,
        "local" => ctx.local_activity("matrix.echo", json!([value])).await?,
        "side_effect" => {
            let value = value.clone();
            ctx.side_effect(move || value)?
        }
        "child" => child(ctx, value, false).await?,
        "signal" => ctx.wait_signal("value").await?[0].clone(),
        "fits_map" => json!(ctx.wait_signal_as::<(BTreeMap<String, Value>,)>(place).await?.0),
        "fits_list" => json!(ctx.wait_signal_as::<(Vec<Value>,)>(place).await?.0),
        "fits_optional" => json!(ctx.wait_signal_as::<(Option<String>,)>(place).await?.0),
        "fits_float" => json!(ctx.wait_signal_as::<(f64,)>(place).await?.0),
        "message" => {
            let received = ctx.message_stream("values")?.receive(1).await?;
            serde_value(&received[0].arguments[0])
        }
        "update" | "update_error" => {
            let name = if place == "update" { "value" } else { "fail" };
            let seen = ctx.clone();
            ctx.wait_condition(ConditionWaitOptions::new("value", "v1"), move || Ok(!seen.updates(name)?.is_empty())).await?;
            ctx.updates(name)?[0][0].clone()
        }
        "activity_error" => message(ctx.activity_with_options("matrix.fail", ActivityOptions::new().retry_policy(ActivityRetryPolicy::new(1)), json!([value])).await)?,
        "local_error" => message(ctx.local_activity("matrix.fail", json!([value])).await)?,
        "clock" => {
            ctx.activity("matrix.echo", json!(["first"])).await?;
            let before = ctx.replay_now()?;
            let (seen, options) = (ctx.clone(), ConditionWaitOptions::new("go", "v1"));
            let options = match value.as_u64() {
                Some(seconds) if seconds > 0 => options.timeout(Duration::from_secs(seconds)),
                _ => options,
            };
            let is_true = move || Ok(seen.signals("value")?.iter().chain(seen.updates("value")?.iter()).any(|given| given[0] == "go"));
            let met = ctx.wait_condition(options, is_true).await?;
            let read = json!([before.to_string(), ctx.replay_now()?.to_string(), met.is_satisfied()]);
            let first = { let read = read.clone(); ctx.side_effect(move || read)? };
            json!([first, read])
        }
        "local_type" => match ctx.local_activity("matrix.fail.typed", json!([value])).await {
            Err(Error::ActivityFailed(failed)) => json!(failed.exception_type),
            other => other.map(|_| Value::Null)?,
        },
        "open_wait" => {
            let echo = json!(["in the scope"]);
            match text {
                "signal" => {
                    let waits = ctx.start(ctx.wait_signal("value"));
                    let seen = ctx.open_cancellation_scope(false).await?.context().activity("matrix.echo", echo).await?;
                    waits.await?;
                    seen
                }
                "condition" => {
                    let state = ctx.clone();
                    let there = move || Ok(!state.signals("value")?.is_empty());
                    let waits = ctx.start(ctx.wait_condition(ConditionWaitOptions::new("value", "v1"), there));
                    let seen = ctx.open_cancellation_scope(false).await?.context().activity("matrix.echo", echo).await?;
                    waits.await?;
                    seen
                }
                _ => {
                    let stream = ctx.message_stream("values")?;
                    let waits = ctx.start(Box::pin(stream.receive(1)));
                    let seen = ctx.open_cancellation_scope(false).await?.context().activity("matrix.echo", echo).await?;
                    waits.await?;
                    seen
                }
            }
        }
        "child_error" => message(child(ctx, value, true).await)?,
        "race" => {
            let state = ctx.clone();
            let condition = || ParallelOperation::condition(ConditionWaitOptions::new("go", "v1"), move || Ok(!state.signals("value")?.is_empty()));
            let queue = std::env::var("TASK_QUEUE").unwrap_or_default();
            let members = match value["open"].as_str().unwrap_or_default() {
                "timer" => vec![ParallelOperation::timer(Duration::from_secs(600)), children(&queue, &value["wins"])],
                "condition" => vec![condition(), children(&queue, &value["wins"])],
                _ => vec![children("matrix-nowhere", &json!(["late", "late"])), condition()],
            };
            match ctx.select(members).await?.value {
                Some(ParallelResult::Condition(met)) => json!(met.is_satisfied()),
                Some(ParallelResult::Group(ended)) => ended.into_iter().map(|child| match child {
                    ParallelResult::ChildWorkflow(child) => child.result,
                    other => json!(format!("{other:?}")),
                }).collect(),
                other => json!(format!("{other:?}")),
            }
        }
        "scope_reason" => {
            let scope = ctx.open_cancellation_scope(false).await?;
            scope.cancel(Some(text))?;
            match scope.context().sleep(Duration::from_secs(600)).await {
                Err(Error::CancellationScopeRequested(cancelled)) => json!(cancelled.context.root_context().reason()),
                other => other.map(|_| Value::Null)?,
            }
        }
        "ending" => end(ctx, value).await?,
        "cancel_reason" => {
            let waited = ctx.wait_condition(ConditionWaitOptions::new("never", "v1"), || Ok(false)).await;
            let _shield = ctx.cancellation_shield()?;
            ctx.activity("matrix.echo", json!(["cleanup"])).await?;
            waited.map(|_| Value::Null)?
        }
        _ => Value::Null,
    })
}

/// A message's argument as JSON.
pub fn serde_value(value: &durable_workflow::AvroValue) -> Value {
    use durable_workflow::AvroValue::*;
    match value {
        Null => Value::Null,
        Boolean(value) => json!(value),
        Long(value) => json!(value),
        Double(value) => json!(value),
        String(value) => json!(value),
        Array(items) => items.iter().map(serde_value).collect(),
        Map(entries) => entries.iter().map(|(key, value)| (key.clone(), serde_value(value))).collect(),
        other => json!(format!("{other:?}")),
    }
}

pub fn register(worker: &mut Worker) -> Result<()> {
    worker.register_replayed_workflow(WORKFLOW, || (), |ctx, input: Value, _| async move {
        let case = input[0].as_str().unwrap_or_default().parse::<Value>()?;
        let place = case["place"].as_str().unwrap_or_default();
        let seen = match case["nested"].as_str() {
            Some(kind) => json!(depth(&set(&ctx, place, &nested(kind, case["levels"].as_u64().unwrap_or_default())).await?)),
            None => set(&ctx, place, &case["value"]).await?,
        };
        let live = if place.starts_with("local_") {
            let seen = seen.clone();
            ctx.side_effect(move || seen)?
        } else {
            Value::Null
        };
        ctx.sleep(Duration::from_secs(1)).await?;
        ctx.wait_signal("done").await?;
        if place == "workflow_error" {
            return Err(raise(&case["value"]));
        }
        let seen = if seen.get("refused").is_some() && place != "memo" { seen } else { json!({"value": seen, "live": live}) };
        Ok(json!(seen.to_string()))
    });
    worker.register_replayed_query(WORKFLOW, "trace", |_, _: std::sync::Arc<()>, _| async move { Ok(json!(["replayed"])) });
    crate::signals::declare(worker, WORKFLOW, &["done", "value"])?;
    worker.declare_workflow_signal::<(BTreeMap<String, Value>,)>(WORKFLOW, "fits_map")?;
    worker.declare_workflow_signal::<(Vec<Value>,)>(WORKFLOW, "fits_list")?;
    worker.declare_workflow_signal::<(Option<String>,)>(WORKFLOW, "fits_optional")?;
    worker.declare_workflow_signal::<(f64,)>(WORKFLOW, "fits_float")?;
    worker.register_update(WORKFLOW, "value", |_, input| async move { Ok(input[0].clone()) });
    worker.register_update(WORKFLOW, "fail", |_, input| async move { Err::<Value, _>(raise(&input[0])) });
    worker.register_workflow(CHILD, |_, input: Value| async move { if input[1] == true { Err(raise(&input[0])) } else { Ok(input[0].clone()) } });
    worker.register_activity("matrix.echo", |_, input| async move { Ok(input[0].clone()) });
    worker.register_activity("matrix.fail.typed", |_, input| async move {
        Err::<Value, _>(ActivityError::new(input[0].as_str().unwrap_or_default(), "it fails").non_retryable(true).into())
    });
    worker.register_activity("matrix.fail", |_, input| async move { Err::<Value, _>(raise(&input[0])) });
    Ok(())
}
