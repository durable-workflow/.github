"""Read-only helpers over a run's history events."""

from __future__ import annotations

from . import avro


class History:
    def __init__(self, events: list[dict]) -> None:
        self.events = sorted(events, key=lambda e: e["sequence"])

    def __len__(self) -> int:
        return len(self.events)

    def types(self) -> list[str]:
        return [e["event_type"] for e in self.events]

    def of(self, *event_types: str, **match) -> list[dict]:
        out = []
        for event in self.events:
            if event_types and event["event_type"] not in event_types:
                continue
            payload = event.get("payload") or {}
            if all(payload.get(k) == v for k, v in match.items()):
                out.append(event)
        return out

    def first(self, *event_types: str, **match):
        found = self.of(*event_types, **match)
        return found[0] if found else None

    def has(self, *event_types: str, **match) -> bool:
        return bool(self.of(*event_types, **match))

    def at(self, sequence: int, *event_types: str) -> list[dict]:
        """Events recorded for one authored workflow sequence (payload.sequence)."""
        return [
            e
            for e in self.events
            if (e.get("payload") or {}).get("sequence") == sequence
            and (not event_types or e["event_type"] in event_types)
        ]

    def outcome(self, sequence: int):
        """(event_type, payload) of the terminal event for an authored activity, timer or child, or None."""
        terminal = {
            "ActivityCompleted",
            "ActivityFailed",
            "ActivityCancelled",
            "ActivityTimedOut",
            "TimerFired",
            "TimerCancelled",
            "ChildRunCompleted",
            "ChildRunFailed",
            "ChildRunCancelled",
            "ChildRunTerminated",
        }
        for event in self.at(sequence):
            if event["event_type"] in terminal:
                return event["event_type"], event.get("payload") or {}
        return None

    def max_authored_sequence(self) -> int:
        top = 0
        for event in self.events:
            seq = (event.get("payload") or {}).get("sequence")
            if isinstance(seq, int) and event["event_type"] not in ("StartAccepted", "WorkflowStarted"):
                top = max(top, seq)
        return top

    def tail(self, n: int = 12) -> list[str]:
        return [f"{e['sequence']} {e['event_type']}" for e in self.events[-n:]]


def payload_value(payload: dict, *keys: str):
    """Decode the first {codec, blob} envelope found under one of the keys."""
    for key in keys:
        env = payload.get(key)
        if isinstance(env, dict) and "blob" in env:
            return avro.decode_envelope(env)
        if isinstance(env, str) and payload.get("payload_codec") == "avro":
            return avro.decode(env)
    raise KeyError(f"no payload envelope under {keys}: {sorted(payload)}")
