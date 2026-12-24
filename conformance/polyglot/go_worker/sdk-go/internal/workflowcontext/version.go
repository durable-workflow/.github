package workflowcontext

import "errors"

// WithVersionReader binds the numeric marker reader for offline replay.
func WithVersionReader(ctx Context, read func(string, Source) (int, error)) Context {
	ctx.version = read
	return ctx
}

// RecordedVersion reads a numeric version from the current replay position.
func RecordedVersion(ctx Context, changeID string, source Source) (int, error) {
	if ctx.version == nil {
		return 0, errors.New("numeric version markers require untracked offline replay")
	}
	ctx.observe()
	return ctx.version(changeID, source)
}

// WithGetVersionRuntime binds ranged version markers to the replay engine.
func WithGetVersionRuntime(ctx Context, get func(string, int, int, Source) (int, error)) Context {
	ctx.getVersion = get
	return ctx
}

// GetVersion records or replays a ranged version marker.
func GetVersion(ctx Context, changeID string, minSupported, maxSupported int, source Source) (int, error) {
	if ctx.getVersion == nil {
		return 0, errors.New("workflow version markers require an executing workflow")
	}
	ctx.observe()
	return ctx.getVersion(changeID, minSupported, maxSupported, source)
}
