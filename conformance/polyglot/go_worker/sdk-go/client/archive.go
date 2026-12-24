package client

import "context"

// ArchiveOptions configures Archive.
type ArchiveOptions struct {
	// Reason is recorded with the run. It must be valid UTF-8 of at most
	// 1000 characters and may be empty.
	Reason string
}

// ArchiveReceipt identifies the Server's archive command.
type ArchiveReceipt struct {
	CommandID string
}

// Archive keeps the selected run, which must be closed: the Server then
// leaves it alone when the namespace's retention removes other runs of its
// age. Archiving a run again changes nothing and is no error.
//
// A run that is still open is refused with Code "run_not_closed", and a run
// that is no longer the workflow's current run with
// "historical_run_command_rejected", both with HTTP status 409. Archive sends
// one request and doesn't retry it.
func (h *Handle[Out]) Archive(ctx context.Context, options ArchiveOptions) (ArchiveReceipt, error) {
	commandID, err := h.closeRun(ctx, "archive", "archived", "archive", options.Reason)
	return ArchiveReceipt{CommandID: commandID}, err
}
