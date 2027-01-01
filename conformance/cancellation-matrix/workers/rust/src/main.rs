//! The Rust worker of the cancellation matrix, for the cases of exits.py and races-v1.json. See README.md.

mod checkpoints;
mod conflicts;
mod children;
mod handles;
mod overlaps;
mod programs;
mod awaits;
mod kept;
mod layers;
mod signals;
mod starts;
mod steps;
mod losers;
mod nested;
mod outside;
mod messages;
mod misread;
mod reports;
mod unwritable;
mod values;

use durable_workflow::{
    json, ActivityError, ActivityOptions, ActivityRetryPolicy, CancellationPolicy, CancellationScope, ChildWorkflowOptions, Client, ConditionWaitOptions, ConditionWaitResult, Error, LocalActivityOptions, ParallelFailurePolicy, ParallelOperation, QueryContext, Result,
    StickyCacheOptions, Value, Worker, WorkflowContext,
};
use durable_workflow::testing::{WorkflowEnvironment, WorkflowHistory};
use std::{env, error::Error as _, time::Duration};

fn is(case: &Value, key: &str, value: &str) -> bool {
    case[key] == json!(value)
}

fn cancelled(error: &Error) -> bool {
    matches!(error, Error::CooperativeCancellationRequested(_) | Error::CancellationScopeRequested(_))
}

fn kind(error: &Error) -> &'static str {
    match error {
        Error::CooperativeCancellationRequested(_) => "run",
        Error::CancellationScopeRequested(_) => "scope",
        _ if error.to_string().contains("replaced") => "replaced",
        _ if error.to_string().contains("wrapped") && names_cancellation(error) => "wrapped",
        _ => "other",
    }
}

fn names_cancellation(error: &Error) -> bool {
    let mut source = error.source();
    while let Some(cause) = source {
        if cause.downcast_ref::<Error>().is_some_and(cancelled) {
            return true;
        }
        source = cause.source();
    }
    false
}

fn wrapped(error: Error) -> Error {
    ActivityError::new("Wrapped", "wrapped").with_source(error).into()
}

fn replaced() -> Error {
    ActivityError::new("Replaced", "replaced").into()
}

async fn wait(ctx: &WorkflowContext, case: &Value) -> Result<()> {
    let long = Duration::from_secs(if case["settles"] == json!(true) { 8 } else { 600 });
    let step = |label: &str| ParallelOperation::activity("matrix.step", json!([label]));
    match case["step"].as_str().unwrap_or_default() {
        "activity" => ctx.activity("matrix.step", json!(["step"])).await.map(|_| ()),
        "timer" => ctx.sleep(long).await.map(|_| ()),
        "child" => {
            let queue = env::var("TASK_QUEUE").unwrap_or_default();
            ctx.start_child_workflow("matrix.child", ChildWorkflowOptions::new(queue), json!([])).await.map(|_| ())
        }
        "condition" => {
            let state = ctx.clone();
            ctx.wait_condition(ConditionWaitOptions::new("go", "go-v1"), move || Ok(!state.signals("go")?.is_empty())).await.map(|_| ())
        }
        "group" => ctx.parallel(vec![step("member"), ParallelOperation::timer(long)]).await.map(|_| ()),
        "selection" => ctx.select(vec![step("member"), ParallelOperation::timer(Duration::from_secs(600))]).await.map(|_| ()),
        _ => Err(replaced()),
    }
}

async fn waiting(ctx: &WorkflowContext, scope: &WorkflowContext, case: &Value) -> Result<()> {
    let within = is(case, "place", "shield_in_scope");
    {
        let _shield = if within { Some(ctx.cancellation_shield()?) } else { None };
        wait(scope, case).await?;
        if within || is(case, "place", "scope_in_shield") {
            scope.activity("matrix.step", json!(["held"])).await?;
            println!("held");
        }
    }
    if within {
        scope.activity("matrix.step", json!(["after"])).await?;
    }
    Ok(())
}

/// The innermost scope: what the case does with the cancellation before it leaves.
async fn inside(ctx: &WorkflowContext, scope: &WorkflowContext, case: &Value) -> Result<()> {
    match waiting(ctx, scope, case).await {
        Err(error) if cancelled(&error) => {
            if case["records"] == json!(true) {
                ctx.side_effect(|| "leaving".to_string())?;
            }
            match case["leaves"].as_str().unwrap_or_default() {
                "handled" => Ok(()),
                "wrapped" => Err(wrapped(error)),
                "replaced" => Err(replaced()),
                _ => Err(error),
            }
        }
        other => other,
    }
}

/// The ID of the run's nth scope, for an update. A new worker's handler runs before the workflow does, so it reads history.
fn opened(ctx: &QueryContext, nth: usize) -> Result<String> {
    let mut scopes = ctx.history_events().iter().filter(|event| event.event_type == "CancellationScopeOpened");
    let scope = scopes.nth(nth).and_then(|event| event.payload["scope_id"].as_str());
    scope.map(str::to_string).ok_or_else(|| Error::WorkerLoop("no such scope is open".into()))
}

fn this_scope(ctx: &WorkflowContext) -> Option<CancellationScope> {
    ctx.current_cancellation_scope()
}

async fn in_scope(ctx: &WorkflowContext, case: &Value, innermost: &mut Option<String>) -> Result<()> {
    ctx.cancellation_scope(false, |outer| async move {
        *innermost = this_scope(&outer).map(|scope| scope.id().to_string());
        if !is(case, "place", "inner") {
            return inside(ctx, &outer, case).await;
        }
        let result = outer
            .cancellation_scope(false, |inner| async move {
                *innermost = this_scope(&inner).map(|scope| scope.id().to_string());
                inside(ctx, &inner, case).await
            })
            .await;
        match result {
            Err(error) if cancelled(&error) && is(case, "leaves", "handled_outside") => Ok(()),
            other => other,
        }
    })
    .await
}

async fn follow(ctx: &WorkflowContext, case: &Value, innermost: &mut Option<String>) -> Result<Value> {
    if is(case, "place", "root") {
        wait(ctx, case).await?;
    } else {
        let _shield = if is(case, "place", "scope_in_shield") { Some(ctx.cancellation_shield()?) } else { None };
        in_scope(ctx, case, innermost).await?;
    }
    // The scope returned, so the run's cancellation arrives here.
    ctx.activity("matrix.step", json!(["after"])).await?;
    Ok(json!("after"))
}

fn retried() -> ActivityOptions {
    ActivityOptions::new().retry_policy(ActivityRetryPolicy::new(5))
}

fn once() -> ActivityOptions {
    ActivityOptions::new().retry_policy(ActivityRetryPolicy::new(1))
}

async fn clean(ctx: &WorkflowContext, label: &str) -> Result<()> {
    ctx.activity_with_options("matrix.cleanup", retried(), json!([label])).await.map(|_| ())
}

async fn run(ctx: WorkflowContext, case: Value) -> Result<Value> {
    ctx.activity("matrix.step", json!(["lead"])).await?;
    let mut innermost = None;
    if is(&case, "cleans", "saga") {
        let mut saga = ctx.saga();
        saga.add_compensation_with_options("matrix.cleanup", retried(), json!(["1"]))?;
        saga.add_compensation_with_options("matrix.cleanup", retried(), json!(["2"]))?;
        let outcome = follow(&ctx, &case, &mut innermost).await;
        return saga.finish(outcome).await;
    }
    let error = match follow(&ctx, &case, &mut innermost).await {
        Err(error) => error,
        done => return done,
    };
    let caught = kind(&error);
    let same_scope = matches!(&error, Error::CancellationScopeRequested(scoped) if innermost.as_deref() == Some(scoped.context.scope_id()));
    let catches = match case["catches"].as_str().unwrap_or_default() {
        "any" => caught != "other",
        "type" => cancelled(&error),
        _ => same_scope,
    };
    if !catches {
        return Err(error);
    }
    println!("caught:{caught}");
    match case["cleans"].as_str().unwrap_or_default() {
        "nothing" => {}
        "again" => {
            match clean(&ctx, "1").await {
                Err(interrupted) if cancelled(&interrupted) => clean(&ctx, "1").await?,
                other => other?,
            }
            clean(&ctx, "2").await?;
        }
        way => {
            let _shield = if way == "shield" { Some(ctx.cancellation_shield()?) } else { None };
            clean(&ctx, "1").await?;
            clean(&ctx, "2").await?;
        }
    }
    match case["ends"].as_str().unwrap_or_default() {
        "returns" => Ok(json!("returned")),
        "wrapped" => Err(wrapped(error)),
        "replaced" => Err(replaced()),
        _ => Err(error),
    }
}

/// The step that a cleanup takes before its activity.
async fn tidy(ctx: &WorkflowContext, kind: &str) -> Result<()> {
    let call = || ParallelOperation::activity("matrix.step", json!(["tidy"]));
    match kind {
        "nothing" | "returns" => Ok(()),
        "child_refused" => {
            let queue = env::var("TASK_QUEUE").unwrap_or_default();
            ctx.start_child_workflow("matrix.refusing", ChildWorkflowOptions::new(queue), json!([])).await.map(|_| ())
        }
        "activity" => ctx.activity("matrix.step", json!(["tidy"])).await.map(|_| ()),
        "refused" => ctx.activity_with_options("matrix.refuse", once(), json!(["tidy"])).await.map(|_| ()),
        "local_activity" => ctx.local_activity("matrix.local", json!(["tidy"])).await.map(|_| ()),
        "timer" => ctx.sleep(Duration::from_secs(1)).await.map(|_| ()),
        "side_effect" => ctx.side_effect(|| "tidy".to_owned()).map(|_| ()),
        "version" => ctx.get_version("tidy", 1, 1).map(|_| ()),
        "memo" => ctx.upsert_memo(json!({"matrix": "tidy"})),
        "selection_timer" => {
            let elsewhere = ParallelOperation::activity_with_options("matrix.step", ActivityOptions::new().task_queue("nobody"), json!(["tidy"]));
            ctx.select(vec![elsewhere, ParallelOperation::timer(Duration::from_secs(1))]).await.map(|_| ())
        }
        "children" => ctx.parallel(vec![child(), child()]).await.map(|_| ()),
        "signal_wait" => ctx.wait_signal("arrive").await.map(|_| ()),
        // Nobody has this ID. History shows that the Server got the signal.
        "external_signal" => ctx.signal_external_workflow("nobody", "arrive", json!([])).await.map(|_| ()),
        "service_call" => match ctx.call_nexus_service("nowhere", "matrix", "tidy", json!([])).await {
            Err(error) if cancelled(&error) => Err(error),
            _ => Ok(()),
        },
        "scope_child" => {
            let queue = env::var("TASK_QUEUE").unwrap_or_default();
            ctx.cancellation_scope(false, |scope| async move {
                scope.start_child_workflow("matrix.child", ChildWorkflowOptions::new(queue), json!([])).await.map(|_| ())
            })
            .await
        }
        "group" => ctx.parallel(vec![call(), ParallelOperation::timer(Duration::from_secs(3))]).await.map(|_| ()),
        "selection" => ctx.select(vec![call(), ParallelOperation::timer(Duration::from_secs(600))]).await.map(|_| ()),
        "child" => {
            let queue = env::var("TASK_QUEUE").unwrap_or_default();
            ctx.start_child_workflow("matrix.child", ChildWorkflowOptions::new(queue), json!([])).await.map(|_| ())
        }
        "scope" => {
            ctx.cancellation_scope(false, |scope| async move { scope.activity("matrix.step", json!(["tidy"])).await.map(|_| ()) }).await
        }
        "condition" => {
            let state = ctx.clone();
            ctx.wait_condition(ConditionWaitOptions::new("tidy", "v1"), move || Ok(!state.signals("go")?.is_empty())).await.map(|_| ())
        }
        "limit" => {
            let options = ConditionWaitOptions::new("tidy", "v1").timeout(Duration::from_secs(6));
            match ctx.wait_condition(options, || Ok(false)).await? {
                ConditionWaitResult::TimedOut => Ok(()),
                _ => Err(Error::WorkerLoop("a condition that is false was met".into())),
            }
        }
        "give_up" | "give_up_in_shield" => {
            let _shield = if kind == "give_up" { None } else { Some(ctx.cancellation_shield()?) };
            give_up(ctx, false).await
        }
        _ => Err(Error::WorkerLoop(format!("no cleanup {kind}"))),
    }
}

fn child() -> ParallelOperation {
    let queue = env::var("TASK_QUEUE").unwrap_or_default();
    ParallelOperation::child_workflow("matrix.child", ChildWorkflowOptions::new(queue), json!([]))
}

/// Opens a scope and cancels it before a long wait in it, `late` after a condition that is true from the start.
async fn give_up(ctx: &WorkflowContext, late: bool) -> Result<()> {
    ctx.cancellation_scope(false, |scope| async move {
        if late {
            match scope.wait_condition(ConditionWaitOptions::new("late", "v1"), || Ok(true)).await {
                // The condition takes the cancellation that the Server requested, and the workflow still cancels the scope.
                Ok(_) | Err(Error::CancellationScopeRequested(_)) => {}
                Err(error) => return Err(error),
            }
        }
        if let Some(scope) = this_scope(&scope) {
            scope.cancel(Some("too slow"))?;
        }
        match scope.sleep(Duration::from_secs(600)).await {
            Err(Error::CancellationScopeRequested(_)) => Ok(()),
            Err(error) => Err(error),
            Ok(_) => Err(Error::WorkerLoop("the wait in a cancelled scope wasn't interrupted".into())),
        }
    })
    .await
}

/// What the workflow of cleanups-v1.json waits for when it is cancelled.
async fn wait_for(ctx: &WorkflowContext, wait: &str) -> Result<()> {
    let long = Duration::from_secs(600);
    let state = ctx.clone();
    let open = move || Ok(!state.signals("go")?.is_empty());
    match wait {
        "timer" => ctx.sleep(long).await.map(|_| ()),
        "activity" => ctx.activity("matrix.step", json!(["held"])).await.map(|_| ()),
        "child" => {
            let queue = env::var("TASK_QUEUE").unwrap_or_default();
            ctx.start_child_workflow("matrix.child", ChildWorkflowOptions::new(queue), json!([])).await.map(|_| ())
        }
        "condition" => ctx.wait_condition(ConditionWaitOptions::new("go", "v1"), open).await.map(|_| ()),
        "signal" => ctx.wait_signal("arrive").await.map(|_| ()),
        "race" => ctx.select(vec![ParallelOperation::condition(ConditionWaitOptions::new("go", "v1"), open), ParallelOperation::timer(long)]).await.map(|_| ()),
        "group" => ctx.parallel(vec![ParallelOperation::activity("matrix.step", json!(["held"])), ParallelOperation::timer(long)]).await.map(|_| ()),
        "in_scope" | "in_scope_plain" => {
            ctx.cancellation_scope(false, |scope| async move { scope.sleep(long).await }).await
        }
        "scope" => {
            ctx.cancellation_scope(false, |scope| async move {
                match scope.sleep(long).await {
                    // The run's own cancellation arrives at the next step outside.
                    Err(Error::CancellationScopeRequested(_)) => Ok(()),
                    other => other,
                }
            })
            .await
        }
        "scopes" => {
            Box::pin(wait_for(ctx, "scope")).await?;
            give_up(ctx, true).await
        }
        _ => Err(Error::WorkerLoop(format!("no wait {wait}"))),
    }
}

/// Waits as the case says, and takes one more step if nothing interrupts it.
async fn interrupted(ctx: &WorkflowContext, case: &Value) -> Result<Value> {
    let read = || async {
        let message = ctx.message_stream("inbox")?.receive_one().await?;
        Ok::<_, Error>(values::serde_value(&message.arguments[0])["label"].clone())
    };
    if !case["reads"].is_null() {
        let label = read().await?;
        if case["reads"] == "last" {
            return Ok(label);
        }
    }
    let is_open = |key: &str| {
        let state = ctx.clone();
        ParallelOperation::condition(ConditionWaitOptions::new(key, "v1"), move || Ok(!state.signals("go")?.is_empty()))
    };
    let timer = || ParallelOperation::timer(Duration::from_secs(600));
    let raced = match case["race"].as_str().unwrap_or_default() {
        "" => wait_for(ctx, case["wait"].as_str().unwrap_or_default()).await,
        "condition" => ctx.select(vec![is_open("go"), timer()]).await.map(|_| ()),
        "signal" => ctx.select(vec![ParallelOperation::signal("arrive"), ParallelOperation::signal("other")]).await.map(|_| ()),
        "child" => ctx.select(vec![child(), timer()]).await.map(|_| ()),
        "conditions" => ctx.parallel(vec![is_open("left"), is_open("right")]).await.map(|_| ()),
        "work" => ctx.activity("matrix.work", json!([case["label"]])).await.map(|_| ()),
        "local" => ctx.local_activity("matrix.held", json!(["1"])).await.map(|_| ()),
        "locals" => {
            let mut ended = Ok(());
            for number in 1..=case["count"].as_u64().unwrap_or(2) {
                ended = ctx.local_activity("matrix.held", json!([number.to_string()])).await.map(|_| ());
                if ended.is_ok() && case["pause"] == number {
                    ended = ctx.sleep(Duration::from_secs(1)).await.map(|_| ());
                }
                if ended.is_err() {
                    break;
                }
            }
            ended
        }
        "local_odd" => {
            let once = ActivityRetryPolicy::new(case["attempts"].as_u64().unwrap_or(1) as u32);
            let options = LocalActivityOptions::new().retry_policy(once);
            match ctx.local_activity_with_options("matrix.odd", options, json!(["odd"])).await {
                Ok(_) => return Err(Error::WorkerLoop("the workflow got a result that no payload can hold".into())),
                Err(error @ Error::ActivityFailed(_)) => {
                    println!("failure {error}");
                    Ok(())
                }
                Err(error) => Err(error),
            }
        }
        name @ ("local_condition" | "local_failing") => {
            let label = if name == "local_failing" { "fails" } else { "1" };
            match ctx.local_activity("matrix.held", json!([label])).await {
                Err(error) if cancelled(&error) || label == "1" => Err(error),
                _ => {
                    let state = ctx.clone();
                    ctx.wait_condition(ConditionWaitOptions::new("held", "v1"), move || Ok(!state.signals("go")?.is_empty())).await.map(|_| ())
                }
            }
        }
        _ => ctx.parallel(vec![child(), child()]).await.map(|_| ()),
    };
    raced?;
    // Mistakes in the code of a workflow for locals-v1.json. The worker fails the task because of them.
    if let Some(fault) = env::var("FAULT").ok().filter(|fault| !fault.is_empty()) {
        if fault == "unread" {
            read().await?;
        }
        return ctx.wait_signal("undeclared").await.map(|_| json!("returned"));
    }
    if !case["reads"].is_null() {
        let mut next = case.clone();
        next["reads"] = json!("last");
        return ctx.continue_as_new(json!([next]));
    }
    ctx.activity(env::var("AFTER").as_deref().unwrap_or("matrix.step"), json!(["after"])).await
}

async fn race(ctx: WorkflowContext, mut case: Value) -> Result<Value> {
    if let Some(id) = case["parent"].as_str().map(str::to_owned) {
        case["parent"] = Value::Null;
        let options = ChildWorkflowOptions::new(env::var("TASK_QUEUE").unwrap_or_default()).workflow_id(id);
        return match ctx.start_child_workflow("matrix.race", options, json!([case])).await {
            Err(Error::ChildWorkflowFailed(_)) => Ok(json!("the child ended")),
            Err(error) => Err(error),
            Ok(_) => Ok(json!("the child finished")),
        };
    }
    let other = env::var("REPLAY_CLEANUP").unwrap_or_default();
    let kind = if other.is_empty() { case["cleanup"].as_str().unwrap_or_default() } else { &other };
    if kind == "saga" || kind == "saga_refused" {
        let mut saga = ctx.saga();
        if kind == "saga" {
            saga.add_compensation_with_options("matrix.cleanup", retried(), json!(["1"]))?;
        } else {
            saga.add_compensation_with_options("matrix.refuse", once(), json!(["tidy"]))?;
        }
        let outcome = interrupted(&ctx, &case).await;
        return saga.finish(outcome).await;
    }
    let outcome = interrupted(&ctx, &case).await;
    if kind != "uncaught" && outcome.as_ref().is_err_and(cancelled) {
        if kind == "continue" {
            return ctx.continue_as_new(json!([case]));
        }
        if kind == "own_error" {
            return Err(refusal());
        }
        let _shield = if is(&case, "wait", "in_scope") { Some(ctx.cancellation_shield()?) } else { None };
        tidy(&ctx, kind).await?;
        clean(&ctx, "1").await?;
        if is(&case, "ends", "own_error") {
            return Err(refusal());
        }
        if kind == "returns" || is(&case, "ends", "returns") {
            return Ok(json!("returned"));
        }
    }
    outcome
}

async fn refunds(ctx: &WorkflowContext, case: &Value) -> Result<()> {
    let _shield = ctx.cancellation_shield()?;
    if let Some(seconds @ 1..) = case["timer"].as_u64() {
        ctx.sleep(Duration::from_secs(seconds)).await?;
    }
    for (number, seconds) in case["seconds"].as_array().into_iter().flatten().enumerate() {
        let input = json!([number.to_string(), seconds]);
        if let Some(beside @ 1..) = case["beside"].as_u64() {
            ctx.parallel(vec![ParallelOperation::activity("matrix.refund", input), ParallelOperation::timer(Duration::from_secs(beside))]).await?;
        } else if case["local"] == true {
            ctx.local_activity("matrix.refund", input).await?;
        } else if case["once"] == true {
            ctx.activity_with_options("matrix.refund", once(), input).await?;
        } else {
            ctx.activity("matrix.refund", input).await?;
        }
    }
    Ok(())
}

async fn refund_scope(ctx: &WorkflowContext, case: &Value) -> Result<()> {
    ctx.cancellation_scope(false, |scope| async move {
        let outer = this_scope(&scope).ok_or_else(replaced)?;
        in_refund_scope(&outer, &scope, case).await
    })
    .await
}

async fn in_refund_scope(outer: &CancellationScope, scope: &WorkflowContext, case: &Value) -> Result<()> {
    if is(case, "where", "saga_waits") {
        let mut saga = scope.saga();
        for (number, seconds) in case["seconds"].as_array().into_iter().flatten().enumerate() {
            saga.add_compensation("matrix.refund", json!([number.to_string(), seconds]))?;
        }
        if is(case, "by", "workflow") {
            scope.sleep(Duration::from_secs(2)).await?;
            outer.cancel(Some("stop"))?;
        }
        let waited = scope.sleep(Duration::from_secs(600)).await;
        return saga.finish(waited).await.map(|_| ());
    }
    if is(case, "by", "workflow") {
        match case["silent"].as_str().unwrap_or_default() {
            "" => scope.sleep(Duration::from_secs(2)).await.map(|_| ())?,
            queue => {
                let waits = CancellationPolicy::WaitCancellationCompleted;
                let options = once().task_queue(queue).start_to_close_timeout(Duration::from_secs(600)).cancellation_policy(waits);
                let silent = ParallelOperation::activity_with_options("matrix.silent", options, json!([]));
                scope.select(vec![silent, ParallelOperation::timer(Duration::from_secs(3))]).await.map(|_| ())?;
            }
        }
        match case["time"].as_u64().unwrap_or_default() {
            0 => outer.cancel(Some("stop"))?,
            seconds => outer.cancel_with_cleanup_timeout(Some("stop"), Duration::from_secs(seconds))?,
        }
    }
    if is(case, "where", "open") {
        refunds(scope, case).await?;
    }
    if is(case, "where", "saga") {
        let mut saga = scope.saga();
        for (number, seconds) in case["seconds"].as_array().into_iter().flatten().enumerate() {
            saga.add_compensation("matrix.refund", json!([number.to_string(), seconds]))?;
        }
        let failed = scope.activity_with_options("matrix.refuse", once(), json!(["step"])).await;
        // The refunds are done, and the next step gets the cancellation.
        match saga.finish(failed).await {
            Err(Error::ActivityFailed(_)) => {}
            other => {
                other?;
            }
        }
    }
    let waited = scope.sleep(Duration::from_secs(600)).await;
    if is(case, "where", "inside") && waited.as_ref().is_err_and(cancelled) {
        refunds(scope, case).await?;
    }
    waited
}

/// Follows a case of refunds-v1.json: a cleanup that takes a while.
async fn refund(ctx: WorkflowContext, case: Value) -> Result<Value> {
    let case = &case;
    let refunded = if case["outer"] == true {
        ctx.cancellation_scope(false, |outer| async move { refund_scope(&outer, case).await }).await
    } else {
        refund_scope(&ctx, case).await
    };
    match refunded {
        Err(error) if cancelled(&error) => {
            if is(case, "where", "after") {
                refunds(&ctx, case).await?;
            }
            if is(case, "by", "client") {
                return Err(error);
            }
        }
        other => other?,
    }
    ctx.activity("matrix.step", json!(["after"])).await
}

fn refusal() -> Error {
    Error::WorkerLoop("the card is closed".into())
}

#[tokio::main]
async fn main() -> std::result::Result<(), Box<dyn std::error::Error>> {
    if let Some(file) = env::var("REPLAY").ok().filter(|file| !file.is_empty()) {
        let worker = Worker::new(Client::new("http://127.0.0.1:1")?, "matrix");
        let mut environment = WorkflowEnvironment::from_worker(worker);
        environment.register_workflow("matrix.race", |ctx, input: Value| async move { race(ctx, input[0].clone()).await });
        environment.register_workflow("matrix.exit", |ctx, input: Value| async move { run(ctx, input[0].clone()).await });
        environment.register_workflow("matrix.refund", |ctx, input: Value| async move { refund(ctx, input[0].clone()).await });
        environment.register_workflow("matrix.children", |ctx, input: Value| async move { children::run(ctx, input[0].clone()).await });
        environment.register_workflow("matrix.handle", |ctx, input: Value| async move { handles::run(ctx, input[0].clone()).await });
        environment.register_workflow("matrix.overlap", |ctx, input: Value| async move { overlaps::run(ctx, input[0].clone()).await });
        environment.register_workflow("matrix.await", |ctx, input: Value| async move { awaits::run(ctx, input[0].clone()).await });
        environment.register_workflow("matrix.kept", kept::kept);
        messages::register(environment.worker_mut())?;
        values::register(environment.worker_mut())?;
        programs::register(environment.worker_mut())?;
        checkpoints::register(environment.worker_mut())?;
        conflicts::register(environment.worker_mut())?;
        steps::register(environment.worker_mut())?;
        unwritable::register(environment.worker_mut());
        reports::register(environment.worker_mut());
        misread::register(environment.worker_mut())?;
        layers::register(environment.worker_mut());
        environment.register_workflow("matrix.nested", |ctx, input: Value| async move { nested::run(ctx, input[0].clone()).await });
        environment.register_workflow("matrix.outside", |ctx, input: Value| async move { outside::run(ctx, input[0].clone()).await });
        environment.register_workflow("matrix.losers", |ctx, input: Value| async move { losers::run(ctx, input[0].clone()).await });
        environment.register_workflow("matrix.starts", |ctx, input: Value| async move { starts::run(ctx, input[0].clone()).await });
        let export: Value = std::fs::read_to_string(file)?.parse()?;
        let events = export["replay_body"]["history_events"].as_array().cloned().unwrap_or_default();
        let report = environment.replay(&WorkflowHistory::from_export(export)?)?;
        println!("replayed to {:?}", report.commands);
        // The SDK compares the other ends itself.
        let cancelled = events.iter().any(|event| {
            matches!(event["type"].as_str(), Some("WorkflowCancelled" | "WorkflowTimedOut"))
                && event["payload"]["cancellation_cleanup"]["outcome"] != "deadline_expired"
                && event["payload"]["timeout_cleanup"]["outcome"] != "expired"
        });
        if cancelled && !report.completed {
            println!("the workflow of a cancelled run still waits");
            return Ok(());
        }
        println!("replay ok");
        return Ok(());
    }
    tracing_subscriber::fmt().with_env_filter("warn").with_ansi(false).init();
    let client = Client::builder(env::var("DW_SERVER_URL")?).token(env::var("DW_AUTH_TOKEN").ok()).build()?;
    let mut worker = Worker::new(client, env::var("TASK_QUEUE")?).poll_timeout(Duration::from_secs(env::var("POLL_SECONDS").map_or(2, |seconds| seconds.parse().unwrap())));
    let cache: usize = env::var("CACHE_SIZE")?.parse()?;
    if let Ok(id) = env::var("WORKER_ID") {
        worker = worker.worker_id(id);
    }
    if cache > 0 {
        worker = worker.sticky_cache(StickyCacheOptions::new(cache))?;
    }
    worker.register_activity("matrix.step", |_, input| async move { Ok(input[0].clone()) });
    checkpoints::register(&mut worker)?;
    conflicts::register(&mut worker)?;
    steps::register(&mut worker)?;
    layers::register(&mut worker);
    children::register(&mut worker)?;
    handles::register(&mut worker)?;
    overlaps::register(&mut worker)?;
    messages::register(&mut worker)?;
    awaits::register(&mut worker);
    kept::register(&mut worker);
    losers::register(&mut worker)?;
    nested::register(&mut worker)?;
    outside::register(&mut worker);
    programs::register(&mut worker)?;
    starts::register(&mut worker);
    unwritable::register(&mut worker);
    reports::register(&mut worker);
    misread::register(&mut worker)?;
    values::register(&mut worker)?;
    worker.register_workflow("matrix.refund", |ctx, input: Value| async move { refund(ctx, input[0].clone()).await });
    worker.register_activity("matrix.refund", |_, input| async move {
        println!("refund {}", input[0].as_str().unwrap_or_default());
        tokio::time::sleep(Duration::from_secs(input[1].as_u64().unwrap_or_default())).await;
        Ok(input[0].clone())
    });
    worker.register_activity("matrix.refuse", |_, _| async move { Err::<Value, _>(refusal()) });
    worker.register_activity("matrix.local", |_, input| async move { Ok(input[0].clone()) });
    worker.register_activity("matrix.cleanup", |_, input| async move { Ok(input[0].clone()) });
    worker.register_activity("matrix.work", |_, input| async move {
        println!("work {}", input[0].as_str().unwrap_or_default());
        tokio::time::sleep(Duration::from_secs(5)).await;
        Ok(input[0].clone())
    });
    worker.register_activity("matrix.odd", |_, input| async move {
        println!("local {}", input[0].as_str().unwrap_or_default());
        Ok(json!(u64::MAX)) // no payload can hold it
    });
    worker.register_activity("matrix.held", |ctx, input| async move {
        println!("local {}", input[0].as_str().unwrap_or_default());
        let release = env::var("RELEASE").unwrap_or_default();
        let one = format!("{release}-{}", input[0].as_str().unwrap_or_default());
        let mut beat = 0;
        while !std::path::Path::new(&release).exists() && !std::path::Path::new(&one).exists() {
            if env::var("BEATS").is_ok() && beat % 10 == 0 {
                ctx.heartbeat(json!({})).await?;
            }
            beat += 1;
            tokio::time::sleep(Duration::from_millis(50)).await;
        }
        if input[0] == "fails" {
            return Err(Error::WorkerLoop("it fails".into()));
        }
        Ok(input[0].clone())
    });
    worker.register_workflow("matrix.refusing", |_, _| async move { Err(refusal()) });
    worker.register_workflow("matrix.child", |_, _| async move { Ok(json!("child")) });
    worker.register_replayed_workflow("matrix.exit", || (), |ctx, input: Value, _| async move { run(ctx, input[0].clone()).await });
    worker.register_replayed_query("matrix.exit", "trace", |_, _: std::sync::Arc<()>, _| async move { Ok(json!(["replayed"])) });
    worker.register_replayed_workflow("matrix.race", || (), |ctx, input: Value, _| async move { race(ctx, input[0].clone()).await });
    worker.register_replayed_query("matrix.race", "trace", |_, _: std::sync::Arc<()>, _| async move { Ok(json!(["replayed"])) });
    crate::signals::declare(&mut worker, "matrix.race", &["go", "arrive", "other"])?;
    for name in ["matrix.exit", "matrix.refund"] {
        worker.register_update(name, "cancel", |ctx, _| async move {
            ctx.request_scope_cancellation(&opened(&ctx, 0)?, Some("stop"))?;
            Ok(json!("asked"))
        });
    }
    crate::signals::declare(&mut worker, "matrix.exit", &["go"])?;
    println!("ready");
    let mut term = tokio::signal::unix::signal(tokio::signal::unix::SignalKind::terminate())?;
    worker
        .run_until(async move {
            term.recv().await;
        })
        .await?;
    Ok(())
}
