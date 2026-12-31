//! Declares the signals of a workflow, with any arguments.

use durable_workflow::{Result, Value, Worker};

pub fn declare(worker: &mut Worker, workflow: &str, signals: &[&str]) -> Result<()> {
    signals.iter().try_for_each(|signal| worker.declare_workflow_signal::<Vec<Value>>(workflow, signal))
}
