//! The workflow of ../../../unwritable-v1.json: a value that no payload can hold.
use std::{collections::BTreeMap, env, time::Duration};

use durable_workflow::{json, ActivityError, AvroValue, ChildWorkflowOptions, Error, Result, Value, Worker, WorkflowContext, WorkflowStreamAppendItem};
use serde::{de::IgnoredAny, ser::Error as _, Deserialize, Deserializer, Serialize, Serializer};

/// What the case asks for, or a value that fits once the code is corrected.
struct Given;

impl Serialize for Given {
    fn serialize<S: Serializer>(&self, to: S) -> std::result::Result<S::Ok, S::Error> {
        match env::var("FAULT").as_deref() {
            Ok("foreign") => Err(S::Error::custom("no payload can hold it")),
            Ok("nan") => to.serialize_f64(f64::NAN),
            Ok("huge") => to.serialize_str(&"x".repeat(3_000_000)),
            Ok("seventeen") => Nested(16).serialize(to),
            Ok("thirty") => Nested(29).serialize(to),
            Ok("deep") => Nested(1_100).serialize(to),
            Ok("wide") => vec![(); 1_100_000].serialize(to),
            _ => to.serialize_str("fine"),
        }
    }
}

/// So many lists inside each other. They exist only while they are written, because a debug build needs a lot of stack for them.
struct Nested(u32);

impl Serialize for Nested {
    fn serialize<S: Serializer>(&self, to: S) -> std::result::Result<S::Ok, S::Error> {
        match self.0 {
            0 => to.serialize_none(),
            levels => to.collect_seq([Self(levels - 1)]),
        }
    }
}

/// The details of a failure. An activity makes them as an `AvroValue`.
fn given() -> AvroValue {
    let nested = |levels| (0..levels).fold(AvroValue::Null, |inner, _| AvroValue::Array(vec![inner]));
    let value = match env::var("FAULT").as_deref() {
        Ok("nan") => AvroValue::Double(f64::NAN),
        Ok("deep") => nested(1_100),
        Ok("huge") => AvroValue::String("x".repeat(3_000_000)),
        Ok("wide") => AvroValue::Array(vec![AvroValue::Null; 1_100_000]),
        _ => nested(29),
    };
    AvroValue::Map([("at".to_string(), value)].into())
}

impl<'de> Deserialize<'de> for Given {
    fn deserialize<D: Deserializer<'de>>(from: D) -> std::result::Result<Self, D::Error> {
        IgnoredAny::deserialize(from).map(|_| Self)
    }
}

#[derive(Deserialize)]
struct Case {
    place: String,
    catches: bool,
    local: bool,
}

async fn step(ctx: &WorkflowContext, place: &str, catches: bool) -> Result<()> {
    match place {
        "heartbeat" | "failure" => ctx.activity("matrix.beats", ((place, catches),)).await.map(drop),
        "local_heartbeat" | "local_failure" => ctx.local_activity("matrix.beats", ((place, catches),)).await.map(drop),
        "argument" => ctx.activity("matrix.step", (Given,)).await.map(drop),
        "side_effect" => ctx.side_effect(|| Given).map(drop),
        "child" => {
            let queue = env::var("TASK_QUEUE").unwrap_or_default();
            ctx.start_child_workflow("matrix.child", ChildWorkflowOptions::new(queue), (Given,)).await.map(drop)
        }
        "stream" => ctx.append_workflow_stream("output", &[WorkflowStreamAppendItem::new(Given)?], None),
        "memo" => ctx.upsert_memo(BTreeMap::from([("note", Given)])),
        "activity" => ctx.activity("matrix.value", json!([])).await.map(drop),
        "signal" => ctx.signal_external_workflow("nobody", "note", (Given,)).await.map(drop),
        _ => ctx.call_nexus_service("nowhere", "nothing", "none", (Given,)).await.map(drop),
    }
}

pub fn register(worker: &mut Worker) {
    worker.register_typed_workflow("matrix.unwritable", |ctx, case: Case| async move {
        ctx.sleep(Duration::from_secs(1)).await?;
        if case.place == "result" {
            return Ok(Some(Given));
        }
        if let Err(error) = step(&ctx, &case.place, case.catches).await {
            println!("caught {error:.200}");
            // Once the code is corrected, the signal and the service still have no receiver.
            let unanswered = env::var("FAULT").is_err() && ["signal", "service"].contains(&case.place.as_str());
            if !case.catches && !unanswered {
                return Err(error);
            }
        }
        if case.local {
            ctx.local_activity("matrix.beats", (("after", false),)).await?;
        }
        ctx.activity("matrix.step", ("after",)).await?;
        Ok(None)
    });
    worker.register_typed_activity("matrix.beats", |ctx, (place, catches): (String, bool)| async move {
        if place == "after" {
            println!("the local activity ran");
            return Ok("beat".to_string());
        }
        if place.ends_with("failure") {
            return Err(ActivityError::new("matrix.broken", "it broke").non_retryable(true).with_details(given()).into());
        }
        let good = json!({"at": (0..15).fold(json!("good"), |inner, _| json!([inner]))});
        if place == "heartbeat" && matches!(ctx.last_heartbeat_details(), Ok(Some(details)) if *details == good) {
            return Ok("beat".to_string());
        }
        ctx.heartbeat(good).await?;
        if let Err(error) = ctx.heartbeat(BTreeMap::from([("at", Given)])).await {
            println!("the activity caught {error:.200}");
            if !catches {
                return Err(error);
            }
            if place == "local_heartbeat" {
                return Ok("beat".to_string());
            }
        }
        Err(Error::WorkerLoop("the next attempt reads the good details".into()))
    });
    worker.register_typed_activity("matrix.value", |_, _: Value| async move { Ok(Given) });
}
