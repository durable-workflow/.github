//! Declares the signals of a workflow, with any arguments.

use durable_workflow::{Result, Value, Worker};

/// Version 6.20.0 of the SDK takes all names of a workflow in one call, and the next version one signal per call, with its
/// type. A method of `Worker` itself comes before one of a trait, so this file builds with both. Delete `Before` and `Since`
/// when that version is pinned.
trait Since: Sized {
    fn declare_workflow_signals(&mut self, workflow: &str, signals: &[&str]) -> Result<()>;
}

impl Since for Worker {
    fn declare_workflow_signals(&mut self, workflow: &str, signals: &[&str]) -> Result<()> {
        signals.iter().try_for_each(|signal| self.declare_workflow_signal::<Vec<Value>>(workflow, signal))
    }
}

#[allow(dead_code)]
trait Before: Sized {
    fn declare_workflow_signal<T>(&mut self, _: &str, _: &str) -> Result<()> {
        unreachable!("only the next version declares one signal per call")
    }
}

impl Before for Worker {}

pub fn declare(worker: &mut Worker, workflow: &str, signals: &[&str]) -> Result<()> {
    worker.declare_workflow_signals(workflow, signals)
}
