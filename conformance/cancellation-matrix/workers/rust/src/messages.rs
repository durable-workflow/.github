//! The interpreter of the programs of ../../../messages.py. ../../../message-programs.md describes them.
use std::{collections::BTreeMap, future::Future, pin::Pin, sync::{Arc, Mutex}, time::Duration};

use durable_workflow::{json, AvroValue, ConditionWaitOptions, Error, ParallelOperation, ParallelResult, Result, Value, Worker, WorkflowContext};

const WORKFLOW: &str = "matrix.messages";

/// What the workflow has read of each name, and what the runs before this one counted.
#[derive(Clone)]
struct Program {
    program: Arc<Value>,
    read: Arc<Mutex<BTreeMap<String, Vec<i64>>>>,
    /// A local activity can't run in a scope, nor after one was opened.
    has_scopes: bool,
    /// A name is read either with `next_signal`, which has a time limit, or with `wait_signal`, which can be in a race.
    timed: bool,
}

fn any(steps: &Value, found: &dyn Fn(&str) -> bool) -> bool {
    steps.as_array().into_iter().flatten().any(|step| found(step["op"].as_str().unwrap_or_default()) || any(&step["steps"], found))
}

fn is_cancelled(error: &Error) -> bool {
    matches!(error, Error::CooperativeCancellationRequested(_) | Error::CancellationScopeRequested(_))
}

impl Program {
    fn new(program: Value) -> Self {
        let read = ["a", "b", "s", "t"].map(|name| (name.to_string(), program["read"][name].as_array().into_iter().flatten().filter_map(Value::as_i64).collect()));
        // A worker of 6.16 has either local activities or cancellations with a cleanup.
        let has_scopes = std::env::var("NO_LOCAL").is_ok() || any(&program["steps"], &|op| op == "scope" || op.starts_with("given_up"));
        let timed = any(&program["steps"], &|op| op == "timed") && !any(&program["steps"], &|op| op == "race" || op == "any");
        Self { program: Arc::new(program), read: Arc::new(Mutex::new(BTreeMap::from(read))), has_scopes, timed }
    }

    fn reads(&self, name: &str) -> Vec<i64> {
        self.read.lock().unwrap()[name].clone()
    }

    fn left(&self, name: &str) -> usize {
        (self.program["totals"][name].as_u64().unwrap_or_default() as usize).saturating_sub(self.reads(name).len())
    }

    fn push(&self, name: &str, values: &[Value]) {
        self.read.lock().unwrap().get_mut(name).unwrap().push(values[0].as_i64().unwrap_or(-1));
    }

    async fn wait(&self, ctx: &WorkflowContext, name: &str) -> Result<()> {
        let values = if self.timed { ctx.next_signal(name).await? } else { ctx.wait_signal(name).await? };
        self.push(name, &values);
        Ok(())
    }

    async fn take(&self, ctx: &WorkflowContext, name: &str, most: usize) -> Result<()> {
        for message in ctx.message_stream(name)?.receive(most).await? {
            let value = if let Some(AvroValue::Long(value)) = message.arguments.first() { *value } else { -1 };
            self.push(name, &[json!(value)]);
        }
        Ok(())
    }

    /// How many `open` signals or `add` updates arrived, with those of the runs before this one.
    fn arrived(&self, ctx: &WorkflowContext, what: &str) -> Result<u64> {
        let now = if what == "opens" { ctx.signals("open")?.len() } else { ctx.updates("add")?.len() };
        Ok(self.program[what].as_u64().unwrap_or_default() + now as u64)
    }

    fn condition(&self, ctx: &WorkflowContext, what: &'static str, count: u64) -> (String, impl Fn() -> Result<bool> + Send + Sync + 'static) {
        let (program, ctx) = (self.clone(), ctx.clone());
        (format!("{what}-{count}"), move || Ok(program.arrived(&ctx, what)? >= count))
    }

    async fn until(&self, ctx: &WorkflowContext, what: &'static str, count: u64, seconds: Option<u64>) -> Result<()> {
        let (key, is_true) = self.condition(ctx, what, count);
        let options = ConditionWaitOptions::new(key, "v1");
        ctx.wait_condition(match seconds { Some(seconds) => options.timeout(Duration::from_secs(seconds)), None => options }, is_true).await?;
        Ok(())
    }

    async fn race(&self, ctx: &WorkflowContext, names: [&str; 2]) -> Result<()> {
        let won = ctx.select(names.map(ParallelOperation::signal).into()).await?;
        if let Some(ParallelResult::Signal(values)) = won.value {
            self.push(names[won.index], &values);
        }
        Ok(())
    }

    fn follow<'a>(&'a self, ctx: &'a WorkflowContext, steps: &'a [Value]) -> Pin<Box<dyn Future<Output = Result<()>> + Send + 'a>> {
        Box::pin(async move {
            for step in steps {
                self.follow_one(ctx, step).await?;
            }
            Ok(())
        })
    }

    async fn follow_one(&self, ctx: &WorkflowContext, step: &Value) -> Result<()> {
        let mut done = Done(None);
        let ended = self.step(ctx, step).await;
        done.0 = step["op"].as_str();
        ended
    }

    async fn step(&self, ctx: &WorkflowContext, step: &Value) -> Result<()> {
        let (op, name) = (step["op"].as_str().unwrap_or_default(), step["name"].as_str().unwrap_or_default());
        let (seconds, count) = (step["seconds"].as_u64().unwrap_or(1), step["count"].as_u64().unwrap_or_default());
        let timer = |seconds| ParallelOperation::timer(Duration::from_secs(seconds));
        let activity = || ParallelOperation::activity("matrix.step", json!(["step"]));
        let condition = |what| {
            let (key, is_true) = self.condition(ctx, what, count);
            ParallelOperation::condition(ConditionWaitOptions::new(key, "v1"), is_true)
        };
        match op {
            "wait" | "stream" | "given_up" | "given_up_stream" if self.left(name) == 0 => {}
            "wait" => self.wait(ctx, name).await?,
            "timed" if self.timed => {
                if let Some(values) = ctx.next_signal(name).timeout(Duration::from_secs(seconds)).await? {
                    self.push(name, &values);
                }
            }
            "race" | "any" if self.left("a") + self.left("b") > 0 => {
                self.race(ctx, [step["names"][0].as_str().unwrap_or_default(), step["names"][1].as_str().unwrap_or_default()]).await?;
            }
            "stream" => self.take(ctx, name, step["max"].as_u64().unwrap_or(1) as usize).await?,
            "given_up" | "given_up_stream" => {
                let read = ctx.cancellation_scope(false, |at| async move {
                    if let Some(scope) = at.current_cancellation_scope() {
                        scope.cancel_with_cleanup_timeout(Some("given up"), Duration::from_secs(600))?;
                    }
                    if op == "given_up" { self.wait(&at, name).await } else { self.take(&at, name, 1).await }
                });
                let read = read.await;
                if !matches!(read, Err(Error::CancellationScopeRequested(_))) {
                    read?;
                }
            }
            // The workflow's own code is busy, so its task takes this long.
            "block" => {
                let busy = Duration::from_millis(step["ms"].as_u64().unwrap_or_default());
                tokio::task::block_in_place(|| std::thread::sleep(busy));
            }
            "sleep" => ctx.sleep(Duration::from_secs(seconds)).await?,
            "local" if !self.has_scopes => drop(ctx.local_activity("matrix.busy", json!([step["ms"]])).await?),
            "beating" => drop(ctx.activity("matrix.beating", json!([step["ms"]])).await?),
            "activity" | "local" => drop(ctx.activity("matrix.step", json!(["step"])).await?),
            "side_effect" => drop(ctx.side_effect(|| 1)?),
            "condition" => self.until(ctx, "opens", count, Some(seconds)).await?,
            "wait_update" => self.until(ctx, "updates", count, Some(seconds)).await?,
            "race_open" => drop(ctx.select(vec![condition("opens"), timer(seconds)]).await?),
            "race_update" => drop(ctx.select(vec![condition("updates"), timer(seconds)]).await?),
            "race_timer" => {
                let never = ParallelOperation::condition(ConditionWaitOptions::new("never", "v1"), || Ok(false));
                if ctx.select(vec![never, timer(seconds)]).await?.index == 0 {
                    return Err(Error::WorkerLoop("a condition that's never true won the race".into()));
                }
            }
            "race_activity" => drop(ctx.select(vec![activity(), timer(600)]).await?),
            // The Server refuses a group with this condition, so it stands alone.
            "group_open" => self.until(ctx, "opens", count, Some(seconds)).await?,
            "group_update" => self.until(ctx, "updates", count, Some(seconds)).await?,
            "group_activity" | "group_timer" => drop(ctx.parallel(vec![activity(), timer(seconds)]).await?),
            "scope" => {
                ctx.cancellation_scope(false, |at| async move { self.follow(&at, step["steps"].as_array().unwrap()).await }).await?;
            }
            "shield" => {
                let _shield = ctx.cancellation_shield()?;
                self.follow(ctx, step["steps"].as_array().unwrap()).await?;
            }
            "timed" | "race" | "any" | "again" => {} // The top level continues as new.
            _ => return Err(Error::WorkerLoop(format!("unknown step {op}"))),
        }
        Ok(())
    }

    /// Reads what the steps left, and reports everything.
    async fn rest(&self, ctx: &WorkflowContext, cancelled: bool) -> Result<Value> {
        for name in ["s", "t"] {
            while self.left(name) > 0 {
                self.take(ctx, name, 2).await?;
            }
        }
        for name in ["b", "a"] {
            while self.left(name) > 0 {
                self.wait(ctx, name).await?;
            }
        }
        if !cancelled {
            self.until(ctx, "updates", self.program["totals"]["updates"].as_u64().unwrap_or_default(), None).await?;
        }
        let [a, b, s, t] = ["a", "b", "s", "t"].map(|name| self.reads(name));
        let read = json!({"a": a, "b": b, "s": s, "t": t, "updates": self.arrived(ctx, "updates")?}).to_string();
        ctx.activity("matrix.report", json!([read])).await?;
        Ok(json!(read))
    }

    async fn run(&self, ctx: &WorkflowContext) -> Result<Value> {
        let steps = self.program["steps"].as_array().unwrap();
        for (index, step) in steps.iter().enumerate() {
            // Signals that a run took and nobody read end with it.
            if step["op"] == "again" && self.left("a") + self.left("b") == 0 {
                let mut next = (*self.program).clone();
                next["steps"] = json!(steps[index + 1..]);
                next["read"] = json!(*self.read.lock().unwrap());
                next["opens"] = json!(self.arrived(ctx, "opens")?);
                next["updates"] = json!(self.arrived(ctx, "updates")?);
                return ctx.continue_as_new(json!([next.to_string()]));
            }
            self.follow_one(ctx, step).await?;
        }
        self.rest(ctx, false).await
    }
}

/// Panics if the worker drops the run while it waits for the step. No other run may notice.
struct Done<'a>(Option<&'a str>);

impl Drop for Done<'_> {
    fn drop(&mut self) {
        // A second panic at once would end the process, whoever caught the first.
        if !std::thread::panicking() {
            self.0.expect("the step has ended");
        }
    }
}

pub fn register(worker: &mut Worker) -> Result<()> {
    worker.register_workflow(WORKFLOW, |ctx, input: Value| async move {
        let program = Program::new(input[0].as_str().unwrap_or_default().parse::<Value>()?);
        match program.run(&ctx).await {
            Err(error) if is_cancelled(&error) => {
                let _shield = ctx.cancellation_shield()?;
                program.rest(&ctx, true).await?;
                Err(error)
            }
            result => result,
        }
    });
    for signal in ["a", "b", "open"] {
        worker.declare_workflow_signal::<(i64,)>(WORKFLOW, signal)?;
    }
    worker.register_update(WORKFLOW, "add", |_, input| async move { Ok(input[0].clone()) });
    worker.register_activity("matrix.report", |_, input| async move { Ok(input[0].clone()) });
    worker.register_activity("matrix.beating", |ctx, input| async move {
        ctx.heartbeat(json!({})).await?;
        tokio::time::sleep(Duration::from_millis(input[0].as_u64().unwrap_or_default())).await;
        Ok(json!("beating"))
    });
    worker.register_activity("matrix.busy", |_, input| async move {
        tokio::time::sleep(Duration::from_millis(input[0].as_u64().unwrap_or_default())).await;
        Ok(Value::Null)
    });
    Ok(())
}
