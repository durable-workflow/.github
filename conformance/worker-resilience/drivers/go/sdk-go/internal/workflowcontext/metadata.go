package workflowcontext

import "errors"

// MetadataUpsert is a prepared upsert_memo or upsert_search_attributes
// command. Exactly one of Memo and Attributes is set.
type MetadataUpsert struct {
	// Memo is the Avro blob of the memo entries map. A null value removes
	// its key.
	Memo string
	// Attributes maps each search attribute key to its JSON value, or to nil
	// to remove it, and Types maps each non-nil key to its canonical type.
	Attributes map[string]any
	Types      map[string]string
}

// WithMetadataRuntime provides the replay-owned memo and search attribute
// upserts.
func WithMetadataRuntime(ctx Context, upsert func(MetadataUpsert, Source) error) Context {
	ctx.metadata = upsert
	return ctx
}

// UpsertMetadata records or replays one memo or search attribute upsert.
func UpsertMetadata(ctx Context, upsert MetadataUpsert, source Source) error {
	if ctx.metadata == nil {
		return errors.New("memo and search attribute upserts require an executing workflow")
	}
	ctx.observe()
	return ctx.metadata(upsert, source)
}
