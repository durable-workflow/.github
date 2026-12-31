//! What an update's handler sees of the updates and signals before it (updates/README.md).
use durable_workflow::{decode_payload, json, Error, PayloadEnvelope, QueryContext, Result, Value, Worker};

const WORKFLOW: &str = "polyglot.rust.update-views";

fn view(ctx: &QueryContext) -> Result<Value> {
    let mut looks = Vec::new();
    for event in ctx.history_events() {
        let name = event.payload["update_name"].as_str().unwrap_or_default();
        if event.event_type != "UpdateApplied" || !matches!(name, "look" | "checked-look") {
            continue;
        }
        let arguments = &event.payload["arguments"];
        let envelope = PayloadEnvelope {
            codec: arguments["codec"].as_str().unwrap_or_default().into(),
            blob: arguments["blob"].as_str().unwrap_or_default().into(),
        };
        let arguments = decode_payload::<Vec<Value>>(&envelope)?;
        let request = arguments.first().ok_or_else(|| Error::Codec("look arguments missing".into()))?;
        looks.push(request["id"].clone());
    }
    Ok(json!({"looks": looks, "notes": ctx.signals("views-note").len()}))
}

pub fn register(worker: &mut Worker) {
    worker.register_workflow(WORKFLOW, |ctx, _input| async move {
        ctx.wait_signal("views-finish").await?;
        Ok(json!(ctx.updates("look")?.len() + ctx.updates("checked-look")?.len()))
    });
    for signal in ["views-note", "views-finish"] {
        worker
            .declare_workflow_signal::<Vec<Value>>(WORKFLOW, signal)
            .expect("declare the signals of the update views");
    }
    worker.register_query(WORKFLOW, "view", |ctx, _input| async move { view(&ctx) });
    worker.register_update(WORKFLOW, "look", |ctx, _input| async move { view(&ctx) });
    #[cfg(feature = "update-validators")]
    {
        worker.register_update(WORKFLOW, "checked-look", |ctx, _input| async move { view(&ctx) });
        worker.register_update_validator(WORKFLOW, "checked-look", |ctx, input| {
            let seen = view(&ctx).map_err(|error| durable_workflow::UpdateRejection::new(error.to_string()))?;
            if super::first_argument(&input)["expects"] == seen {
                Ok(())
            } else {
                Err(durable_workflow::UpdateRejection::new(format!("The validator sees {seen}.")))
            }
        });
    }
}
