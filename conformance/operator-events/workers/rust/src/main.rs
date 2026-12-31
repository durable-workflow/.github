//! The Rust worker of the operator-event check: ordinary workflows, written as in the guides, with default settings.

use std::{env, fs::OpenOptions, io::Write, time::{Duration, Instant, SystemTime, UNIX_EPOCH}};

use durable_workflow::{
    json, stop_signal, wait_condition, ActivityContext, ActivityError, ChildWorkflowOptions, Client, Error, ParallelOperation, ParallelResult,
    ParentClosePolicy, QueryContext, Result, Value, Worker, WorkflowContext,
};

fn note(step: &Value, phase: &str) {
    let now = SystemTime::now().duration_since(UNIX_EPOCH).map(|time| time.as_secs_f64()).unwrap_or_default();
    let line = json!({"t": now, "worker": env::var("WORKER_NAME").unwrap_or_default(), "id": step["id"], "step": step["step"], "phase": phase});
    let mut steps = OpenOptions::new().append(true).create(true).open(env::var("STEPS_FILE").unwrap_or_default()).expect("the steps file opens");
    steps.write_all(format!("{line}\n").as_bytes()).expect("the steps file takes a line");
}

async fn run(step: Value) -> Result<Value> {
    note(&step, "start");
    tokio::time::sleep(Duration::from_secs_f64(step["seconds"].as_f64().unwrap_or_default())).await;
    note(&step, "end");
    Ok(step["step"].clone())
}

/// Stops when the run is cancelled.
async fn quote(ctx: ActivityContext, step: Value) -> Result<Value> {
    note(&step, "start");
    let end = Instant::now() + Duration::from_secs_f64(step["seconds"].as_f64().unwrap_or_default());
    while Instant::now() < end {
        tokio::time::sleep(Duration::from_millis(500)).await;
        ctx.heartbeat(json!({})).await?;
    }
    note(&step, "end");
    Ok(step["step"].clone())
}

fn work(plan: &Value, name: &str, number: usize) -> Value {
    json!([{"id": plan["id"], "step": name, "seconds": plan["seconds"][number]}])
}

fn timer(plan: &Value) -> Duration {
    Duration::from_secs(plan["timer"].as_u64().unwrap_or_default())
}

fn cancelled(error: &Error) -> bool {
    matches!(error, Error::CancellationScopeRequested(_) | Error::CooperativeCancellationRequested(_))
}

/// The items that have arrived and aren't packed yet, and whether the cart is closed.
fn look(ctx: &WorkflowContext, done: &[Value]) -> Result<(Vec<Value>, bool)> {
    let items = ctx.signals("item")?.into_iter().chain(ctx.updates("add")?).map(|item| item[0]["number"].clone());
    Ok((items.filter(|item| !done.contains(item)).collect(), !ctx.signals("close")?.is_empty()))
}

async fn cart(ctx: &WorkflowContext, plan: &Value) -> Result<Value> {
    let mut packed = plan["packed"].as_array().cloned().unwrap_or_default();
    if plan["open"] != true {
        ctx.activity("shop.step", work(plan, "open", 0)).await?;
    }
    let mut done = Vec::new();
    loop {
        let (waiting, known) = (ctx.clone(), done.clone());
        wait_condition!(ctx, format!("item-{}", done.len()), move || {
            let (items, closed) = look(&waiting, &known)?;
            Ok(closed || !items.is_empty())
        })
        .await?;
        let Some(item) = look(ctx, &done)?.0.into_iter().next() else {
            return Ok(json!(packed.iter().map(Value::to_string).collect::<Vec<_>>().join(",")));
        };
        ctx.activity("shop.step", work(plan, &format!("pack-{item}"), 1)).await?;
        packed.push(item.clone());
        done.push(item);
        let (items, closed) = look(ctx, &done)?;
        if done.len() >= 3 && items.is_empty() && !closed {
            let mut next = plan.clone();
            next["open"] = json!(true);
            next["packed"] = json!(packed);
            return ctx.continue_as_new(json!([next]));
        }
    }
}

fn register(worker: &mut Worker) -> Result<()> {
    worker.register_workflow("shop.order", |ctx, input| async move {
        let plan = input[0].clone();
        ctx.activity("shop.step", work(&plan, "reserve", 0)).await?;
        ctx.sleep(timer(&plan)).await?;
        ctx.local_activity("shop.check", work(&plan, "check", 1)).await?;
        ctx.activity("shop.step", work(&plan, "ship", 2)).await?;
        Ok(json!("shipped"))
    });
    worker.register_workflow("shop.approval", |ctx, input| async move {
        let plan = input[0].clone();
        ctx.activity("shop.step", work(&plan, "reserve", 0)).await?;
        let waiting = ctx.clone();
        wait_condition!(ctx, "approved", move || Ok(!waiting.signals("approve")?.is_empty())).await?;
        let by = ctx.signals("approve")?[0][0]["by"].as_str().unwrap_or_default().to_owned();
        ctx.activity("shop.step", work(&plan, "ship", 1)).await?;
        Ok(json!(format!("{by} {}", ctx.updates("add-note")?.len())))
    });
    worker.declare_workflow_signal::<Vec<Value>>("shop.approval", "approve")?;
    worker.register_update("shop.approval", "add-note", |_: QueryContext, args| async move { Ok(args[0]["text"].clone()) });
    worker.register_workflow("shop.parcel", |ctx, input| async move {
        let plan = input[0].clone();
        ctx.activity("shop.step", work(&plan, "pack", 0)).await?;
        ctx.sleep(timer(&plan)).await?;
        ctx.activity("shop.step", work(&plan, "ship", 1)).await?;
        Ok(json!("parcel"))
    });
    worker.register_workflow("shop.fulfil", |ctx, input| async move {
        let plan = input[0].clone();
        let parcel = |number: usize| {
            let mut child = plan.clone();
            let id = format!("{}-{number}", plan["id"].as_str().unwrap_or_default());
            child["id"] = json!(id);
            let options = ChildWorkflowOptions::new(plan["queue"].as_str().unwrap_or_default()).workflow_id(id).parent_close_policy(ParentClosePolicy::Terminate);
            ParallelOperation::child_workflow("shop.parcel", options, json!([child]))
        };
        let parcels = ctx.parallel(vec![parcel(1), parcel(2)]).await?;
        let results: Vec<_> = parcels
            .iter()
            .filter_map(|parcel| match parcel {
                ParallelResult::ChildWorkflow(child) => child.result.as_str(),
                _ => None,
            })
            .collect();
        Ok(json!(results.join(" ")))
    });
    worker.register_workflow("shop.trip", |ctx, input| async move {
        let plan = input[0].clone();
        let mut saga = ctx.saga();
        let outcome = async {
            ctx.activity("shop.step", work(&plan, "flight", 0)).await?;
            saga.add_compensation("shop.step", work(&plan, "refund-flight", 1))?;
            ctx.activity("shop.step", work(&plan, "hotel", 2)).await?;
            saga.add_compensation("shop.step", work(&plan, "refund-hotel", 3))?;
            ctx.activity("shop.charge", work(&plan, "charge", 4)).await?;
            Ok(json!("booked"))
        }
        .await;
        saga.finish(outcome).await
    });
    worker.register_workflow("shop.cancelled", |ctx, input| async move {
        let plan = input[0].clone();
        let shipped = ctx
            .cancellation_scope(false, |scope| {
                let step = work(&plan, "ship", 0);
                async move { scope.activity("shop.step", step).await }
            })
            .await;
        match shipped {
            Err(error) if cancelled(&error) => {
                let _shield = ctx.cancellation_shield()?;
                ctx.activity("shop.step", work(&plan, "refund", 1)).await?;
                Err(error)
            }
            other => other,
        }
    });
    worker.register_workflow("shop.quoted", |ctx, input| async move {
        let plan = input[0].clone();
        let shipped = async {
            ctx.local_activity("shop.quote", work(&plan, "quote", 0)).await?;
            ctx.activity("shop.step", work(&plan, "ship", 2)).await
        }
        .await;
        match shipped {
            Err(error) if cancelled(&error) => {
                let _shield = ctx.cancellation_shield()?;
                ctx.activity("shop.step", work(&plan, "refund", 1)).await?;
                Err(error)
            }
            other => other,
        }
    });
    // Refunds with a long local activity.
    worker.register_workflow("shop.tidied", |ctx, input| async move {
        let plan = input[0].clone();
        match ctx.activity("shop.step", work(&plan, "ship", 0)).await {
            Err(error) if cancelled(&error) => {
                let _shield = ctx.cancellation_shield()?;
                ctx.local_activity("shop.check", work(&plan, "refund", 1)).await?;
                Err(error)
            }
            other => other,
        }
    });
    worker.register_workflow("shop.change", |ctx, input| async move {
        let plan = input[0].clone();
        let shipped = ctx
            .cancellation_scope(false, |scope| {
                let step = work(&plan, "old", 0);
                async move { scope.activity("shop.step", step).await }
            })
            .await;
        let result = match shipped {
            Err(error) if cancelled(&error) => {
                let _shield = ctx.cancellation_shield()?;
                ctx.activity("shop.step", work(&plan, "refund", 1)).await?;
                "changed"
            }
            other => {
                other?;
                "kept"
            }
        };
        ctx.activity("shop.step", work(&plan, "ship", 2)).await?;
        Ok(json!(result))
    });
    worker.register_update("shop.change", "change", |ctx: QueryContext, _| async move {
        // The scope that the workflow is waiting in.
        let Some(scope) = ctx.cancellation_scope_id() else { return Ok(json!("too late")) };
        ctx.request_scope_cancellation(&scope, Some("the order has changed"))?;
        Ok(json!("asked"))
    });
    // Takes items until the customer closes the cart. After every third item it continues as new.
    worker.register_workflow("shop.cart", |ctx, input| async move {
        let plan = input[0].clone();
        match cart(&ctx, &plan).await {
            Err(error) if cancelled(&error) => {
                let _shield = ctx.cancellation_shield()?;
                ctx.activity("shop.step", work(&plan, "refund", 2)).await?;
                Err(error)
            }
            other => other,
        }
    });
    worker.declare_workflow_signal::<Vec<Value>>("shop.cart", "item")?;
    worker.declare_workflow_signal::<Vec<Value>>("shop.cart", "close")?;
    worker.register_update("shop.cart", "add", |_: QueryContext, args| async move { Ok(args[0]["number"].clone()) });
    worker.register_activity("shop.step", |_, input| async move { run(input[0].clone()).await });
    worker.register_activity("shop.check", |_, input| async move { run(input[0].clone()).await });
    worker.register_activity("shop.quote", |ctx, input| async move { quote(ctx, input[0].clone()).await });
    worker.register_activity("shop.charge", |_, input| async move {
        run(input[0].clone()).await?;
        Err::<Value, _>(ActivityError::new("shop.card_refused", "The card is refused.").non_retryable(true).into())
    });
    Ok(())
}

#[tokio::main]
async fn main() -> std::result::Result<(), Box<dyn std::error::Error>> {
    let client = Client::builder(env::var("DURABLE_WORKFLOW_SERVER_URL")?).token(env::var("DURABLE_WORKFLOW_AUTH_TOKEN").ok()).build()?;
    let mut worker = Worker::new(client, env::var("TASK_QUEUE")?);
    register(&mut worker)?;
    worker.run_until(stop_signal()).await?;
    Ok(())
}
