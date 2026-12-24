// Package names validates names shared by the control plane and worker.
package names

import (
	"strings"
	"unicode/utf8"
)

// Valid reports whether name fits the SDK's UTF-8 wire-name contract.
func Valid(name string) bool {
	return name != "" && len(name) <= 255 && utf8.ValidString(name)
}

// TrimWire removes the same edge characters as the Server's Laravel request
// normalization. Keep the set pinned to laravel_trim in Native Server.
func TrimWire(name string) string {
	return strings.TrimFunc(name, func(ch rune) bool {
		switch ch {
		case '\x00', '\t', '\n', '\v', '\f', '\r', ' ',
			'\u0085', '\u00a0', '\u00ad', '\u034f', '\u061c',
			'\u115f', '\u1160', '\u1680', '\u17b4', '\u17b5', '\u180e',
			'\u2028', '\u2029', '\u202f', '\u205f', '\u2800',
			'\u3000', '\u3164', '\ufeff', '\uffa0', '\U0001d159', '\U000e0020':
			return true
		default:
			return ch >= '\u2000' && ch <= '\u200f' ||
				ch >= '\u2060' && ch <= '\u2065' ||
				ch >= '\u206a' && ch <= '\u206f' ||
				ch >= '\U0001d173' && ch <= '\U0001d17a'
		}
	})
}

// MessageStreamSignal is the runtime signal that delivers inbound message
// stream messages. Workflow code and clients can't declare or send it.
const MessageStreamSignal = "__durable_workflow_message_stream"

// Reserved reports whether a signal name belongs to the workflow runtime.
func Reserved(name string) bool {
	return name == MessageStreamSignal
}
