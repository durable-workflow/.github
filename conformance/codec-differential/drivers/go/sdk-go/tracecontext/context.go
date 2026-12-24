// Package tracecontext carries an explicitly supplied W3C trace parent.
package tracecontext

import "context"

type parentKey struct{}

// WithTraceParent returns a context for a client request. An empty or invalid
// value clears any parent inherited from ctx.
func WithTraceParent(ctx context.Context, parent string) context.Context {
	if !ValidTraceParent(parent) {
		parent = ""
	}
	return context.WithValue(ctx, parentKey{}, parent)
}

// TraceParent returns the explicitly set W3C trace parent, or an empty string.
func TraceParent(ctx context.Context) string {
	parent, _ := ctx.Value(parentKey{}).(string)
	return parent
}

// ValidTraceParent reports whether parent matches the supported W3C version
// 00 profile with nonzero trace and parent identifiers.
func ValidTraceParent(parent string) bool {
	if len(parent) != 55 || parent[:3] != "00-" || parent[35] != '-' || parent[52] != '-' {
		return false
	}
	traceID, spanID, flags := parent[3:35], parent[36:52], parent[53:]
	return validHex(traceID, true) && validHex(spanID, true) && validHex(flags, false)
}

func validHex(value string, nonzero bool) bool {
	seenNonzero := false
	for i := 0; i < len(value); i++ {
		b := value[i]
		if !(b >= '0' && b <= '9' || b >= 'a' && b <= 'f') {
			return false
		}
		seenNonzero = seenNonzero || b != '0'
	}
	return seenNonzero || !nonzero
}
