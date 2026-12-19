//! Runs the Rust SDK's Avro Value decoder over a corpus of payload blobs and
//! prints each outcome in the codec differential harness format.

use durable_workflow::{decode_avro_value, AvroValue, PayloadEnvelope};
use serde_json::{json, Value};

fn hex(bytes: &[u8]) -> String {
    bytes.iter().map(|byte| format!("{byte:02x}")).collect()
}

fn canonical(value: &AvroValue) -> Value {
    match value {
        AvroValue::Null => json!({ "null": null }),
        AvroValue::Boolean(b) => json!({ "boolean": b }),
        AvroValue::Long(n) => json!({ "long": n.to_string() }),
        AvroValue::Double(f) => json!({ "double": format!("{:016x}", f.to_bits()) }),
        AvroValue::Bytes(b) => json!({ "bytes": hex(b) }),
        AvroValue::String(s) => json!({ "string": s }),
        AvroValue::Array(items) => json!({ "array": items.iter().map(canonical).collect::<Vec<_>>() }),
        AvroValue::Map(entries) => json!({
            "map": entries.iter().map(|(key, item)| json!([key, canonical(item)])).collect::<Vec<_>>()
        }),
    }
}

fn code_of(message: &str) -> String {
    let end = message.find(':').unwrap_or(message.len());
    let candidate = &message[..end];
    let typed = !candidate.is_empty()
        && candidate.starts_with(|c: char| c.is_ascii_lowercase())
        && candidate
            .chars()
            .all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == '_');
    if typed {
        candidate.to_string()
    } else {
        "untyped_error".to_string()
    }
}

fn main() {
    let mut args = std::env::args().skip(1);
    let (Some(path), None) = (args.next(), args.next()) else {
        eprintln!("usage: decode CORPUS.json");
        std::process::exit(2);
    };
    let text = std::fs::read_to_string(&path).unwrap_or_else(|error| {
        eprintln!("{path}: {error}");
        std::process::exit(2);
    });
    let corpus: Value = serde_json::from_str(&text).unwrap_or_else(|error| {
        eprintln!("{path}: {error}");
        std::process::exit(2);
    });
    let mut results = Vec::new();
    for case in corpus["cases"].as_array().expect("cases array") {
        let id = case["id"].as_str().expect("case id");
        let blob = case["blob"].as_str().expect("case blob");
        let envelope = PayloadEnvelope {
            codec: "avro".to_string(),
            blob: blob.to_string(),
        };
        results.push(match decode_avro_value(&envelope) {
            Ok(value) => json!({ "id": id, "accepted": true, "value": canonical(&value) }),
            Err(error) => {
                let message = match &error {
                    durable_workflow::Error::Codec(message) => message.clone(),
                    other => other.to_string(),
                };
                json!({
                    "id": id,
                    "accepted": false,
                    "code": code_of(&message),
                    "message": error.to_string(),
                })
            }
        });
    }
    println!("{}", json!({ "sdk": "rust", "results": results }));
}
