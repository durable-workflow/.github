"""The cases for values that a workflow sets: every place in every form.

The Server records a value as it was sent. A worker that compares it in another form refuses its own step at the next
replay, and the run stands still. A value that the Server refuses does the same, because the task comes back.
"""

TEXTS = {"pad": "  x  ", "empty": "", "spaces": "   "}
JSON = {**TEXTS, "map": {}, "keyed": {"0": " a ", "1": ""}, "list": [], "items": ["  a ", "b", ""], "float": 2.0}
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
        for form, value in TEXTS.items():
            add(place, form, value)
    for place in ("scope_reason", "cancel_reason"):
        for form, value in TEXTS.items():
            add(place, form, value)
    return found


# An SDK may refuse a value with a clear error before it sends anything. The workflow gets that error.
REFUSES = {"rust": {"string.empty", "string.spaces", "keyword.empty", "keyword.spaces"}}
