"""The cases for values that a workflow sets: every place in every form.

The Server records a value as it was sent. A worker that compares it in another form refuses its own step at the next
replay, and the run stands still. A value that the Server refuses does the same, because the task comes back.
"""

import itertools

TEXTS = {"pad": "  x  ", "empty": "", "spaces": "   "}
JSON = {**TEXTS, "map": {}, "keyed": {"0": " a ", "1": ""}, "list": [], "items": ["  a ", "b", ""], "float": 2.0}
# The texts of an error that a Server or an SDK is tempted to change.
REPORTS = {**TEXTS, "nul": "before\0after", "nuls": "\0x\0", "lines": "\nx\n", "written": "before\\u0000after", "long": "x" * 71_680}
# `gives_up`: the cleanup cancels a scope of its own, and the workflow ends with that cancellation. `wraps`: it ends with
# an error that wraps the interruption. In Go, that's how an error is passed on, so there it's still the interruption.
ENDINGS = {"finishes": "completed", "throws": "failed", "gives_up": "failed", "wraps": "failed", "too_late": "expired", "own_error": "failed"}
# The arrays and maps around each other that a payload can hold.
DEEPEST = 1024
# The bytes that the Server takes for a search attribute.
LONG, SHORT = 2048, 255


def cases() -> list[dict]:
    """Each has a place, a form, the value, and `back` if another value has to come back."""
    found = []

    def add(place: str, form: str, value, **more) -> None:
        found.append({"id": f"{place}.{form}", "place": place, "value": value, **more})

    for place in ("memo", "activity", "local", "side_effect", "child", "signal", "update", "message"):
        for form, value in JSON.items():
            add(place, form, value)
        if place != "memo":  # the Server takes only small memos
            for form in ("maps", "lists"):
                add(place, f"deepest_{form}", None, nested=form)
    # The handler declares its type. A signal that fits it is never withdrawn, however it looks.
    for form, value in {"map.empty": {}, "map.numbers": {"2024": 5, "1": "a"}, "list.empty": [], "optional.null": None, "float.whole": 5}.items():
        kind, _, form = form.partition(".")
        add(f"fits_{kind}", form, value)
    for place, limit in (("string", LONG), ("keyword", SHORT)):
        for form, value in TEXTS.items():
            add(place, form, value)
        # Too long only because of its spaces: the SDK leaves them out.
        add(place, "limit", "x" * limit + "  ", back="x" * limit)
    for form, value in {"pad": ["  x  "], "empty": [""], "spaces": ["   "], "list": [], "items": JSON["items"]}.items():
        add("keywords", form, value)
    add("keywords", "limit", ["x" * SHORT + "  "], back=["x" * SHORT])
    add("float", "float", 2.0)
    # The value is the error's message. Without one, the report names the error's type.
    for place in ("activity_error", "local_error", "child_error", "workflow_error", "update_error"):
        for form, value in REPORTS.items():
            add(place, form, value)
    # Here the value is the error's type. The Server's column for it has 255 characters.
    for form, value in {"nul": "Before\0After", "long": "T" * 300}.items():
        add("local_type", form, value)
    for place in ("scope_reason", "cancel_reason"):
        for form, value in TEXTS.items():
            add(place, form, value)
    # Here the value is the time limit of a condition in seconds, or 0. `steps` says what a client sends, and
    # how many seconds after the wait began. Only `go` makes the condition true.
    go, noise = ("signal", 0, "go"), [("signal", 0, "noise"), ("signal", 1, "go")]
    for form, seconds, steps in (("signal", 0, [go]), ("update", 0, [("update", 0, "go")]), ("limit", 1, []), ("noise", 0, noise), ("noise_limit", 600, noise)):
        add("clock", form, seconds, steps=steps)
    # A signal, an update and the time limit together. Each of them may end the wait.
    for after in (1.8, 1.9, 1.95, 2.0, 2.05, 2.1):
        add("clock", f"together_{after}", 2, steps=[("signal", after, "go"), ("update", 0, "go")])
    # A wait that is still open when the workflow opens a cancellation scope in the same task. The value is what it waits for.
    # Only Rust and TypeScript can write that.
    for form, sdks in (("signal", ("rust", "typescript")), ("condition", ("rust", "typescript")), ("message", ("rust",))):
        add("open_wait", form, form, sdks=sdks)
    # A race whose second member wins while the first one is still open. The value is the first member and what the second
    # one gives: the results of a group of children, or `true` for a condition. The Server allows no more than two members.
    for form, still_open, wins in (("after_timer", "timer", ["one", "two", "three"]), ("after_condition", "condition", ["one", "two"]), ("after_group", "group", True)):
        add("race", form, {"open": still_open, "wins": wins}, back=wins)
    # How a cleanup ends, and what the Server records about it. The workflow waits outside a scope, in one, or in one of
    # a child, and a client cancels the run or its time limit is reached (.github#985).
    for where, by, how in itertools.product(("root", "scope", "child"), ("cancel", "limit"), ("finishes", "throws", "gives_up", "wraps", "too_late")):
        if where != "child" or how in ("finishes", "gives_up"):
            add("ending", f"{where}.{by}.{how}", {"where": where, "by": by, "how": how})
    # The workflow cancels the scope itself. While it cleans up, the run is cancelled, too, and it ends with the scope's error.
    add("ending", "own_scope.cancel.own_error", {"where": "own_scope", "by": "cancel", "how": "own_error"})
    return found


# A fault of a published SDK that a release will fix: the case, what it says then, and the issue. A case that passes, or
# fails in another way, isn't excused.
KNOWN = {sdk: {
    f"{place}.deepest_{kind}": ("the update's answer has 0 levels" if place == "update" else "it stood still", issue)
    for place in ("activity", "local", "side_effect", "child", "update") for kind in ("maps", "lists")
} for sdk, issue in (("go", "https://github.com/durable-workflow/sdk-go/pull/646"), ("python", "https://github.com/durable-workflow/sdk-python/issues/823"))}

# An SDK may refuse a value with a clear error before it sends anything. The workflow gets that error.
REFUSES = {"rust": {"string.empty", "string.spaces", "keyword.empty", "keyword.spaces"}}
