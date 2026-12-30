//! Declares the signals of a workflow, with any arguments.

use durable_workflow::{Result, Value, Worker};

/// Version 6.20.0 of the SDK declares names, and the next version a type for each signal. A method of `Worker` itself comes
/// before one of a trait, so this file builds with both. Delete `Before` and `Since` when that version is pinned.
trait Before: Sized {
    fn declare_workflow_signal<T>(&mut self, workflow: &str, signal: &str) -> Result<()>;
}

impl Before for Worker {
    fn declare_workflow_signal<T>(&mut self, workflow: &str, signal: &str) -> Result<()> {
        self.declare_workflow_signals(workflow, &[signal])
    }
}

#[allow(dead_code)]
trait Since: Sized {
    fn declare_workflow_signals(&mut self, _: &str, _: &[&str]) -> Result<()> {
        unreachable!("only the version before has names alone")
    }
}

impl Since for Worker {}

pub fn declare(worker: &mut Worker, workflow: &str, signals: &[&str]) -> Result<()> {
    signals.iter().try_for_each(|signal| worker.declare_workflow_signal::<Vec<Value>>(workflow, signal))
}
