//! The interpreter of the random programs: ../../../random-programs.md has the format.
use std::{
    collections::{HashMap, HashSet},
    env,
    fmt::Debug,
    future::{poll_fn, Future},
    pin::Pin,
    sync::{atomic::{AtomicBool, AtomicUsize, Ordering}, Arc, LazyLock, Mutex},
    task::Poll,
    time::{Duration, Instant, SystemTime, UNIX_EPOCH},
};

use durable_workflow::{
    json, ActivityCall, ActivityContext, ActivityError, ActivityOptions, ActivityRetryPolicy, CancellationPolicy, CancellationScope, ChildWorkflowOptions, ConditionWaitOptions, DurableOperationHandle, Error, LocalActivityOptions,
    ParallelOperation, ParentClosePolicy, Result, Value, Worker, WorkerSessionOptions, WorkflowContext,
};

use crate::cancelled;

const WORKFLOW: &str = "matrix.program";
const WORK: &str = "matrix.program.work";

/// The places at which this worker has waited.
static BLOCKED: LazyLock<Mutex<HashSet<String>>> = LazyLock::new(Mutex::default);

type Later<'a, T> = Pin<Box<dyn Future<Output = Result<T>> + Send + 'a>>;

#[derive(Clone)]
enum Kept {
    Loser(DurableOperationHandle),
    Started(Arc<Mutex<Option<Later<'static, String>>>>),
}

/// What the workflow saw, and when.
#[derive(Default)]
struct Seen {
    lines: Mutex<Vec<(String, String)>>,
    /// What a step with `sets` changes, and a condition with `flag` waits for.
    flag: Arc<AtomicBool>,
}

#[derive(Default)]
struct Program {
    seen: Seen,
    kept: Mutex<HashMap<String, Kept>>,
    cleaning: AtomicUsize,
    /// The run's cancellation reached the workflow. Only asked for, it can still wait for the end of a shield.
    interrupted: AtomicBool,
    /// The scopes that the workflow is in, with their numbers in the program.
    open: Mutex<Vec<(Value, CancellationScope)>>,
    /// What each scope gave the workflow, also after it has left it.
    left: Mutex<HashMap<String, WorkflowContext>>,
}

fn text(value: &Value) -> String {
    value.as_str().map_or_else(|| value.to_string(), str::to_string)
}

/// Rust has no duration below 0.
fn seconds(value: &Value) -> Duration {
    Duration::from_secs_f64(value.as_f64().unwrap_or_default().max(0.0))
}

fn list(value: &Value) -> &[Value] {
    value.as_array().map_or(&[], Vec::as_slice)
}

/// A step failed, which the program goes on after. Any other error is the workflow's end.
fn failed(error: &Error) -> bool {
    matches!(error, Error::ActivityFailed(_) | Error::ChildWorkflowFailed(_) | Error::ParallelFailed(_) | Error::DurableOperationCancelled(_))
}

/// What failed. Of a group, also which members had completed.
fn why(error: &Error) -> String {
    match error {
        Error::ParallelFailed(group) => format!("{error}, after {:?}", group.completed.iter().map(|member| &member.member_path).collect::<Vec<_>>()),
        _ => error.to_string(),
    }
}

fn fault(what: &str) -> Error {
    Error::WorkerLoop(format!("FAULT {what}"))
}

fn policy(step: &Value) -> CancellationPolicy {
    match step["on_cancel"].as_str() {
        Some("wait_cancellation_completed") => CancellationPolicy::WaitCancellationCompleted,
        Some("abandon") => CancellationPolicy::Abandon,
        _ => CancellationPolicy::TryCancel,
    }
}

/// The times before the next attempts, at most one for each.
fn backoff(step: &Value, attempts: u64) -> Vec<Duration> {
    let seconds = step["backoff"].as_u64().map_or(vec![1, 2], |one| vec![one]);
    seconds.into_iter().take(attempts as usize - 1).map(Duration::from_secs).collect()
}

fn activity(step: &Value) -> ActivityOptions {
    let mut options = ActivityOptions::new();
    if step["limit"].is_u64() {
        options = options.start_to_close_timeout(seconds(&step["limit"]));
    }
    if step["on_cancel"].is_string() {
        options = options.cancellation_policy(policy(step));
    }
    if step["heartbeat"].is_u64() {
        options = options.heartbeat_timeout(seconds(&step["heartbeat"]));
    }
    if step["within"].is_u64() {
        options = options.schedule_to_close_timeout(seconds(&step["within"]));
    }
    if let Some(attempts) = step["attempts"].as_u64() {
        options = options.retry_policy(ActivityRetryPolicy::new(attempts as u32).backoff_intervals(backoff(step, attempts)));
    }
    options
}

fn child(step: &Value) -> ChildWorkflowOptions {
    let mut options = ChildWorkflowOptions::new(env::var("TASK_QUEUE").unwrap_or_default());
    if step["on_cancel"].is_string() {
        options = options.cancellation_policy(policy(step));
    }
    match step["on_close"].as_str() {
        Some("terminate") => options.parent_close_policy(ParentClosePolicy::Terminate),
        Some(_) => options.parent_close_policy(ParentClosePolicy::RequestCancellation),
        None => options,
    }
}

fn condition(ctx: &WorkflowContext, step: &Value, seen: &Seen) -> (ConditionWaitOptions, impl Fn() -> Result<bool> + Send + Sync + 'static) {
    let (ctx, count) = (ctx.clone(), |what: &str| step[what].as_u64().unwrap_or_default() as usize);
    let (signals, notes) = (count("signals"), count("notes"));
    let options = ConditionWaitOptions::new(format!("signals-{}", step["id"]), "v1");
    let options = if step["seconds"].is_number() { options.timeout(seconds(&step["seconds"])) } else { options };
    let flag = (step["flag"] == true).then(|| seen.flag.clone());
    (options, move || Ok(flag.as_ref().map_or(true, |flag| flag.load(Ordering::SeqCst)) && ctx.signals("go")?.len() >= signals && ctx.updates("note")?.len() >= notes))
}

/// An activity's argument. With what the workflow saw last, a replay that sees something else doesn't fit its history.
fn noted(step: &Value, seen: &Seen) -> Value {
    let mut step = step.clone();
    if step["seen"].is_null() {
        step["seen"] = json!(seen.lines.lock().unwrap().last());
    }
    step
}

fn members(ctx: &WorkflowContext, step: &Value, seen: &Seen) -> Vec<ParallelOperation> {
    list(&step["members"]).iter().map(|one| member(ctx, one, seen)).collect()
}

fn member(ctx: &WorkflowContext, step: &Value, seen: &Seen) -> ParallelOperation {
    match step["op"].as_str().unwrap_or_default() {
        "activity" => ParallelOperation::activity_with_options(WORK, activity(step), json!([noted(step, seen)])),
        "child" => ParallelOperation::child_workflow(WORKFLOW, child(step), json!([step])),
        "timer" => ParallelOperation::timer(seconds(&step["seconds"])),
        "signal" => ParallelOperation::signal(text(&step["name"])),
        "condition" => {
            let (options, is_true) = condition(ctx, step, seen);
            ParallelOperation::condition(options, is_true)
        }
        _ => ParallelOperation::group(members(ctx, step, seen)),
    }
}

async fn said<T: Debug>(step: impl Future<Output = Result<T>>) -> Result<String> {
    step.await.map(|value| format!("{value:?}"))
}

/// An activity, or one that runs in the workflow's own worker.
fn worked(ctx: &WorkflowContext, step: &Value, seen: &Seen) -> ActivityCall {
    let input = json!([noted(step, seen)]);
    if step["local"] != true {
        let call = ctx.activity_with_options(WORK, activity(step), input);
        return match step["session"].as_u64() {
            Some(lease) => {
                let id = step["sid"].as_str().map_or_else(|| ctx.workflow_identity().expect("a run has an identity").run_id.unwrap_or_default(), str::to_string);
                call.in_worker_session(WorkerSessionOptions::new(id).lease_seconds(lease).ttl_seconds(step["ttl"].as_u64().unwrap_or(1800)))
            }
            None => call,
        };
    }
    let mut options = LocalActivityOptions::new();
    if step["limit"].is_u64() {
        options = options.start_to_close_timeout(seconds(&step["limit"]));
    }
    if step["within"].is_u64() {
        options = options.schedule_to_close_timeout(seconds(&step["within"]));
    }
    if step["heartbeat"].is_u64() {
        options = options.heartbeat_timeout(seconds(&step["heartbeat"]));
    }
    if let Some(attempts) = step["attempts"].as_u64() {
        options = options.retry_policy(ActivityRetryPolicy::new(attempts as u32).backoff_intervals(backoff(step, attempts)));
    }
    ctx.local_activity_with_options(WORK, options, input)
}

/// What the text of an error has, and PostgreSQL can't hold. Rust's own texts never have half a character.
fn odd(step: &Value) -> &'static str {
    if step["odd"].is_string() { " \0" } else { "" }
}

/// The call of one step, which hasn't started yet.
fn call(ctx: &WorkflowContext, step: &Value, seen: &Seen) -> Later<'static, String> {
    match step["op"].as_str().unwrap_or_default() {
        "activity" => Box::pin(said(ctx.start(worked(ctx, step, seen)))),
        "child" => Box::pin(said(ctx.start(ctx.start_child_workflow(WORKFLOW, child(step), json!([step]))))),
        "timer" => Box::pin(said(ctx.start(ctx.sleep(seconds(&step["seconds"]))))),
        "signal" => {
            let signal = ctx.wait_signal(text(&step["name"]));
            Box::pin(async move { signal.await.map(|_| "came".into()) })
        }
        "condition" => {
            let (options, is_true) = condition(ctx, step, seen);
            Box::pin(said(ctx.start(ctx.wait_condition(options, is_true))))
        }
        _ if list(&step["members"]).iter().any(|one| one["sets"] == true) => beside(ctx, step, seen),
        _ => match step["policy"].as_str() {
            Some("settle") => Box::pin(said(ctx.start(ctx.parallel_settled(members(ctx, step, seen))))),
            Some(_) => Box::pin(said(ctx.start(ctx.parallel_cancel_remaining(members(ctx, step, seen))))),
            None => Box::pin(said(ctx.start(ctx.parallel(members(ctx, step, seen))))),
        },
    }
}

/// The members are branches of workflow code beside each other. One of them sets the flag that another one waits for.
fn beside(ctx: &WorkflowContext, step: &Value, seen: &Seen) -> Later<'static, String> {
    let mut branches: Vec<Later<'static, String>> = Vec::new();
    for one in list(&step["members"]) {
        let (branch, flag) = (call(ctx, one, seen), (one["sets"] == true).then(|| seen.flag.clone()));
        branches.push(Box::pin(async move {
            let said = branch.await;
            if let Some(flag) = flag.filter(|_| said.is_ok()) {
                flag.store(true, Ordering::SeqCst);
            }
            said
        }));
    }
    let mut said: Vec<Option<Result<String>>> = branches.iter().map(|_| None).collect();
    Box::pin(async move {
        poll_fn(|context| {
            for (branch, said) in branches.iter_mut().zip(&mut said).filter(|(_, said)| said.is_none()) {
                if let Poll::Ready(ended) = branch.as_mut().poll(context) {
                    *said = Some(ended);
                }
            }
            if said.iter().all(Option::is_some) { Poll::Ready(()) } else { Poll::Pending }
        })
        .await;
        said.into_iter().flatten().collect::<Result<Vec<_>>>().map(|said| format!("{said:?}"))
    })
}

/// Panics if the worker drops the run while it waits for the step. No other run may notice.
struct Waiting(bool);

impl Drop for Waiting {
    fn drop(&mut self) {
        // A second panic at once would end the process, whoever caught the first.
        assert!(!self.0 || std::thread::panicking(), "the step hasn't ended");
    }
}

impl Program {
    /// Notes what the workflow saw, and when. A replay has to come to the same.
    fn see(&self, ctx: &WorkflowContext, step: &Value, what: &str) -> Result<()> {
        let name = if step["id"].is_null() { &step["keep"] } else { &step["id"] };
        let now = format!("{:.6}", ctx.replay_now()?);
        let mut seen = self.seen.lines.lock().unwrap();
        if let Some((last, _)) = seen.last().filter(|(last, _)| now < *last) {
            return Err(fault(&format!("the clock went back from {last} to {now}")));
        }
        seen.push((now, format!("{} {} {what}", text(&step["op"]), text(name))));
        Ok(())
    }

    fn steps<'a>(&'a self, ctx: &'a WorkflowContext, steps: &'a [Value]) -> Later<'a, ()> {
        Box::pin(async move {
            for step in steps {
                match self.step(ctx, step).await {
                    Ok(what) => {
                        self.see(ctx, step, &what)?;
                        if step["sets"] == true {
                            self.seen.flag.store(true, Ordering::SeqCst);
                        }
                    }
                    Err(error) if failed(&error) => self.see(ctx, step, &format!("failed {}", why(&error)))?,
                    Err(error) => return Err(error),
                }
            }
            Ok(())
        })
    }

    /// Nothing may interrupt a cleanup.
    async fn clean(&self, ctx: &WorkflowContext, steps: &[Value]) -> Result<()> {
        self.cleaning.fetch_add(1, Ordering::SeqCst);
        let ended = self.steps(ctx, steps).await;
        self.cleaning.fetch_sub(1, Ordering::SeqCst);
        ended.map_err(|error| if cancelled(&error) { fault("a cleanup was cancelled") } else { error })
    }

    async fn clean_scope(&self, ctx: &WorkflowContext, step: &Value) -> Result<()> {
        let _shield = if step["bare"] == true { None } else { Some(ctx.cancellation_shield()?) };
        self.clean(ctx, list(&step["clean"])).await
    }

    async fn step(&self, ctx: &WorkflowContext, step: &Value) -> Result<String> {
        match step["op"].as_str().unwrap_or_default() {
            "race" => self.race(ctx, step).await,
            "start" => {
                // It starts here, and the workflow goes on.
                self.kept.lock().unwrap().insert(text(&step["keep"]), Kept::Started(Arc::new(Mutex::new(Some(call(ctx, &step["step"], &self.seen))))));
                Ok("started".into())
            }
            "join" => self.join(ctx, step).await,
            "through" => {
                // The workflow kept the scope, and uses it after it has left it.
                let at = self.left.lock().unwrap().get(&text(&step["id"])).cloned().ok_or_else(|| fault("no such scope"))?;
                match call(&at, &step["step"], &self.seen).await {
                    Err(error) if cancelled(&error) => Ok("cancelled".into()),
                    ended => ended,
                }
            }
            "scope" => self.scope(ctx, step).await,
            "shield" => {
                let _shield = ctx.cancellation_shield()?;
                self.steps(ctx, list(&step["steps"])).await.map(|()| "done".into())
            }
            // The workflow takes the cancellation here, and goes on without a shield.
            "caught" => match self.steps(ctx, list(&step["steps"])).await {
                Ok(()) => Err(fault("a call in a cancelled scope went on")),
                Err(error) if cancelled(&error) => Ok("caught".into()),
                Err(error) => Err(error),
            },
            "cancel" => {
                let named = self.open.lock().unwrap().iter().find(|(number, _)| *number == step["id"]).map(|(_, scope)| scope.clone());
                let scope = named.or_else(|| ctx.current_cancellation_scope()).ok_or_else(|| fault("the code isn't in a scope"))?;
                scope.cancel_with_cleanup_timeout(Some("inside"), Duration::from_secs(600)).map(|()| "asked".into())
            }
            "fail" => Err(Error::WorkerLoop(format!("{} meant to fail{}", step["id"], odd(step)))),
            "block" => {
                // The workflow's code takes long, but only once. A replay is quick, so what ended meanwhile comes before the next step in the history.
                let run = ctx.workflow_identity()?.run_id;
                if BLOCKED.lock().unwrap().insert(format!("{run:?} {}", step["id"])) {
                    println!("program {}", json!({ "what": "block", "run": run, "id": step["id"], "ms": step["ms"] }));
                    // Only this workflow. What else runs in the worker gets another thread.
                    tokio::task::block_in_place(|| std::thread::sleep(Duration::from_millis(step["ms"].as_u64().unwrap_or_default())));
                }
                Ok("blocked".into())
            }
            "effect" => {
                // Another value each time that it runs, so the workflow may see only the first one.
                let run = ctx.workflow_identity()?.run_id.clone();
                ctx.side_effect(|| {
                    println!("program {}", json!({ "what": "effect", "run": run, "id": step["id"] }));
                    SystemTime::now().duration_since(UNIX_EPOCH).unwrap_or_default().as_nanos().to_string()
                })
            }
            _ => {
                let mut waiting = Waiting(step["finally"] == true);
                let ended = call(ctx, step, &self.seen).await;
                waiting.0 = false;
                ended
            }
        }
    }

    async fn race(&self, ctx: &WorkflowContext, step: &Value) -> Result<String> {
        let first = ctx.select(members(ctx, step, &self.seen)).await?;
        self.see(ctx, step, &format!("won by {}", first.index))?;
        if step["winner"] == true {
            let again = said(first.handles[first.index].clone().await_result()).await?;
            self.see(ctx, step, &format!("the winner again {again}"))?;
        }
        let loser = first.handles[1 - first.index].clone();
        if step["keep"].is_string() {
            self.kept.lock().unwrap().insert(text(&step["keep"]), Kept::Loser(loser));
        } else if step["loser"] == "await" {
            match loser.await_result().await {
                Ok(value) => self.see(ctx, step, &format!("lost {value:?}"))?,
                Err(error) if failed(&error) => self.see(ctx, step, &format!("lost {}", why(&error)))?,
                Err(error) => return Err(error),
            }
        } else if step["loser"] == "cancel" && step["members"][1 - first.index]["op"] == "timer" {
            loser.cancel().await?;
        }
        match first.failure {
            Some(error) => Err(error),
            None => Ok(format!("{:?}", first.value)),
        }
    }

    async fn join(&self, ctx: &WorkflowContext, step: &Value) -> Result<String> {
        let name = text(&step["keep"]);
        let kept = if step["again"] == true { self.kept.lock().unwrap().get(&name).cloned() } else { self.kept.lock().unwrap().remove(&name) };
        let ended = match kept {
            None => return Ok("nothing".into()),
            Some(Kept::Loser(loser)) => said(loser.await_result()).await,
            Some(Kept::Started(step)) => {
                let step = step.lock().unwrap().take();
                match step {
                    Some(step) => step.await,
                    None => return Ok("nothing".into()),
                }
            }
        };
        match ended {
            // The step was cancelled with its own scope, which the workflow has left.
            Err(Error::CancellationScopeRequested(stopped)) => {
                let in_it = self.open.lock().unwrap().iter().any(|(_, scope)| scope.id() == stopped.context.scope_id());
                if self.cleaning.load(Ordering::SeqCst) == 0 && (in_it || ctx.is_cancellation_requested()?) {
                    return Err(Error::CancellationScopeRequested(stopped));
                }
                Ok("cancelled".into())
            }
            // A cleanup goes on after the run's cancellation too.
            Err(Error::CooperativeCancellationRequested(_)) if self.cleaning.load(Ordering::SeqCst) > 0 => Ok("cancelled".into()),
            ended => ended,
        }
    }

    async fn scope(&self, ctx: &WorkflowContext, step: &Value) -> Result<String> {
        let (before, interrupted) = (ctx.is_cancellation_requested()?, self.interrupted.load(Ordering::SeqCst));
        let within = step["within"] == true;
        let run = ctx.workflow_identity()?.run_id;
        let left = ctx
            .cancellation_scope(step["shield"] == true, |at| async move {
                let scope = at.current_cancellation_scope().ok_or_else(|| fault("the code isn't in a scope"))?;
                self.open.lock().unwrap().push((step["id"].clone(), scope.clone()));
                self.left.lock().unwrap().insert(text(&step["id"]), at.clone());
                // An update's handler has no access to the workflow's scope. It takes the scope's ID.
                println!("program {}", json!({ "what": "opened", "run": run, "scope": step["id"], "name": scope.id() }));
                let ended = self.steps(&at, list(&step["steps"])).await;
                if ended.as_ref().is_err_and(cancelled) {
                    self.see(&at, step, "interrupted")?;
                }
                if within && ended.as_ref().is_err_and(cancelled) {
                    self.clean_scope(&at, step).await?;
                }
                self.open.lock().unwrap().pop();
                ended
            })
            .await;
        match left {
            Ok(()) => Ok("left".into()),
            Err(error) if cancelled(&error) => {
                if matches!(error, Error::CooperativeCancellationRequested(_)) {
                    self.interrupted.store(true, Ordering::SeqCst);
                }
                if !within {
                    self.clean_scope(ctx, step).await?;
                }
                // It can have come from further out. Then it goes on.
                let further = if matches!(error, Error::CooperativeCancellationRequested(_)) {
                    !interrupted
                } else {
                    ctx.is_cancellation_requested()? && !before
                };
                if further { Err(error) } else { Ok("cancelled".into()) }
            }
            Err(error) => Err(error),
        }
    }
}

pub async fn run(ctx: WorkflowContext, program: Value) -> Result<Value> {
    let made = Program::default();
    made.see(&ctx, &json!({ "op": "run" }), "started")?;
    if let Err(error) = made.steps(&ctx, list(&program["steps"])).await {
        if !cancelled(&error) {
            return Err(error);
        }
        if !ctx.is_cancellation_requested()? {
            return Err(fault("the cancellation of a scope left it"));
        }
        made.see(&ctx, &json!({ "op": "run" }), "interrupted")?;
        made.clean(&ctx, list(&program["clean"])).await?;
        let seen = made.seen.lines.lock().unwrap().clone();
        made.clean(&ctx, &[json!({ "op": "activity", "id": "cleaned", "ms": 0, "seen": seen })]).await?;
        return Err(error);
    }
    let seen = made.seen.lines.lock().unwrap().clone();
    Ok(json!(seen))
}

/// Says that the function was stopped, if it's dropped while it waits: at its time limit it doesn't get another turn.
struct Dropped(Option<Value>);

impl Drop for Dropped {
    fn drop(&mut self) {
        if let Some(line) = self.0.take() {
            println!("program {line}");
        }
    }
}

async fn work(ctx: ActivityContext, step: Value) -> Result<Value> {
    let line = |what: &str, how: &str| {
        json!({ "what": what, "run": ctx.run_id(), "id": step["id"], "attempt": ctx.attempt_number, "call": ctx.activity_attempt_id, "local": step["local"] == true, "how": how })
    };
    println!("program {}", line("start", ""));
    let mut dropped = Dropped(Some(line("end", "stopped")));
    let mut say = |how: &str| {
        dropped.0 = None;
        println!("program {}", line("end", how));
    };
    let ends = Instant::now() + Duration::from_millis(step["ms"].as_u64().unwrap_or_default());
    while let Some(left) = ends.checked_duration_since(Instant::now()).filter(|left| !left.is_zero()) {
        if step["silent"] != true {
            if let Err(error) = ctx.heartbeat(json!({})).await {
                say("stopped");
                return Err(error);
            }
        }
        tokio::time::sleep(left.min(Duration::from_millis(step["every"].as_u64().unwrap_or(300)))).await;
    }
    if ctx.attempt_number <= step["fails"].as_u64().unwrap_or_default() {
        say("failed");
        if step["final"] == true {
            return Err(ActivityError::new("matrix.final", format!("unlucky {}", step["id"])).non_retryable(true).into());
        }
        return Err(Error::WorkerLoop(format!("unlucky {}{}", step["id"], odd(&step))));
    }
    say("returned");
    if let Some(session) = ctx.worker_session().filter(|_| step["closes"] == true) {
        session.close("done").await?;
    }
    Ok(json!(format!("did {}", text(&step["id"]))))
}

pub fn register(worker: &mut Worker) -> Result<()> {
    worker.register_workflow(WORKFLOW, |ctx, input: Value| async move { run(ctx, input[0].clone()).await });
    for name in ["go", "one", "two"] {
        worker.declare_workflow_signal::<Vec<Value>>(WORKFLOW, name)?;
    }
    worker.register_update(WORKFLOW, "note", |_, _: Value| async move { Ok(json!("noted")) });
    worker.register_update(WORKFLOW, "cancel", |ctx, input: Value| async move {
        for scope in input.as_array().into_iter().flatten() {
            ctx.request_scope_cancellation_with_cleanup_timeout(scope.as_str().unwrap_or_default(), Some("outside"), Duration::from_secs(600))?;
        }
        Ok(json!("asked"))
    });
    worker.register_activity(WORK, |ctx, input: Value| work(ctx, input[0].clone()));
    Ok(())
}
