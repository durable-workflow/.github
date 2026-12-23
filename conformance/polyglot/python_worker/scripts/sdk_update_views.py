"""Check what an update's handler and validator see: everything before the update, never the update itself."""

from __future__ import annotations

import argparse
import asyncio
import json
import os

from durable_workflow import Client, UpdateRejected, serializer

RUNTIMES = os.environ.get("DURABLE_WORKFLOW_VIEW_RUNTIMES", "").split() or ["go", "php", "python", "rust", "typescript"]
# The Server admits updates to a Go workflow with a query without calling its validator.
VALIDATED = [runtime for runtime in RUNTIMES if runtime != "go"]


def required(name):
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError(f"Set {name} first.")
    return value


def workflow_id(runtime):
    return f"{required('DURABLE_WORKFLOW_VIEW_ID')}-views-{runtime}"


def view(looks, notes):
    return {"looks": list(looks), "notes": notes}


async def events(client, runtime):
    found, token = [], None
    run = (await client.describe_workflow(workflow_id(runtime))).run_id
    while True:
        page = await client.get_history(workflow_id(runtime), run, page_size=100, next_page_token=token)
        found.extend(page["events"])
        token = page.get("next_page_token")
        if not token:
            return found


def answers(history):
    """What each look saw, by its ID, in the order of the application."""
    names, results = {}, {}
    for event in history:
        payload = event["payload"]
        if event["event_type"] == "UpdateApplied" and payload.get("update_name") in ("look", "checked-look"):
            names[payload["update_id"]] = serializer.decode_envelope(payload["arguments"], codec="avro")[0]["id"]
        elif event["event_type"] == "UpdateCompleted" and payload.get("update_id") in names:
            if payload.get("failure_id"):
                raise RuntimeError(f"A look failed: {payload!r}")
            name = names[payload["update_id"]]
            if name in results:
                raise RuntimeError(f"The look {name} was answered twice.")
            results[name] = serializer.decode_envelope(payload["result"], codec="avro")
    return results


async def wait_for(what, check, seconds=100):
    # A killed worker's task comes back after its lease of 60 seconds.
    deadline = asyncio.get_running_loop().time() + seconds
    while not (found := await check()):
        if asyncio.get_running_loop().time() > deadline:
            raise TimeoutError(f"Timed out waiting for {what}.")
        await asyncio.sleep(.25)
    return found


async def note(client, runtime):
    await client.get_workflow_handle(workflow_id(runtime)).signal("views-note")


async def look(client, runtime, name, *, wait="completed", update="look", expects=None):
    request = {"id": name} | ({} if expects is None else {"expects": expects})
    return await client.update_workflow(workflow_id(runtime), update, args=[request], wait_for=wait,
                                        request_id=f"{workflow_id(runtime)}-{name}")


async def expect(client, runtime, stage, expected, now):
    async def complete():
        found = answers(await events(client, runtime))
        return found if len(found) >= len(expected) else None

    found = await wait_for(f"the answers of {runtime}", complete)
    if found != expected:
        raise RuntimeError(f"{runtime}, {stage}: the handlers saw {found!r}, not {expected!r}")
    query = (await client.query_workflow(workflow_id(runtime), "view")).get("result")
    if query != now:
        raise RuntimeError(f"{runtime}, {stage}: the query saw {query!r}, not {now!r}")
    print(json.dumps({"scenario": "update-views", "stage": stage, "runtime": runtime, "saw": found, "query": query}), flush=True)


async def start(client, runtime):
    # Go workflows take one input record.
    argument = {"request": workflow_id(runtime)} if runtime == "go" else workflow_id(runtime)
    handle = await client.start_workflow(workflow_type=f"polyglot.{runtime}.update-views", workflow_id=workflow_id(runtime),
                                         task_queue=f"polyglot-{runtime}", input=[argument])

    async def waiting():
        return (await handle.describe()).status == "waiting"

    await wait_for(f"{runtime} to reach its wait", waiting)


TOGETHER = {"a": view([], 1), "b": view(["a"], 1), "c": view(["a", "b"], 2)}


async def queue(client, runtime):
    """Without a worker: a signal, two updates, a signal and an update, all for the next task."""
    await note(client, runtime)
    for name in ("a", "b"):
        await look(client, runtime, name, wait="accepted")
    await note(client, runtime)
    await look(client, runtime, "c", wait="accepted")


async def together(client, runtime):
    await expect(client, runtime, "one task", TOGETHER, view("abc", 2))
    kinds = [event["event_type"] for event in await events(client, runtime)]
    if kinds[:kinds.index("UpdateCompleted")].count("UpdateApplied") != 3:
        raise RuntimeError(f"{runtime} didn't get the three updates in one task: {kinds!r}")


async def replaced(client, runtime):
    """In a new worker, which replays the run: the same answers, and the next update sees all of them."""
    await expect(client, runtime, "replay", TOGETHER, view("abc", 2))
    await look(client, runtime, "d")
    await expect(client, runtime, "after the replacement", TOGETHER | {"d": view("abc", 2)}, view("abcd", 2))


async def validated(client, runtime):
    """The validator sees what the handler sees. It refuses an update that expects anything else."""
    if runtime not in VALIDATED:
        return
    await note(client, runtime)

    async def applied():
        return [e["event_type"] for e in await events(client, runtime) if e["payload"].get("signal_name") == "views-note"].count("SignalApplied") == 3

    await wait_for(f"the third signal of {runtime}", applied)
    try:
        await look(client, runtime, "refused", update="checked-look", expects=view(["other"], 0))
    except UpdateRejected as error:
        print(json.dumps({"scenario": "update-views", "stage": "refused", "runtime": runtime, "message": str(error)}), flush=True)
    else:
        raise RuntimeError(f"{runtime}: the validator accepted a wrong expectation.")
    await look(client, runtime, "e", update="checked-look", expects=view("abcd", 3))
    await expect(client, runtime, "validator", TOGETHER | {"d": view("abc", 2), "e": view("abcd", 3)}, view("abcde", 3))


async def before_upgrade(client, runtime):
    await start(client, runtime)
    await note(client, runtime)
    for name in ("a", "b"):
        await look(client, runtime, name)
    await expect(client, runtime, "previous release", {"a": view([], 1), "b": view(["a"], 1)}, view("ab", 1))


async def after_upgrade(client, runtime):
    await look(client, runtime, "c")
    await expect(client, runtime, "after the upgrade", {"a": view([], 1), "b": view(["a"], 1), "c": view("ab", 1)}, view("abc", 1))
    await finish(client, runtime)


async def finish(client, runtime):
    handle = client.get_workflow_handle(workflow_id(runtime))
    looks = len(answers(await events(client, runtime)))
    await handle.signal("views-finish")
    result = await handle.result(timeout=60, poll_interval=.25)
    if result != looks:
        raise RuntimeError(f"{runtime}: the workflow counted {result!r} updates, not {looks}.")


async def main():
    parser = argparse.ArgumentParser()
    phases = (start, queue, together, replaced, validated, before_upgrade, after_upgrade, finish)
    parser.add_argument("phase", choices=[phase.__name__ for phase in phases])
    phase = globals()[parser.parse_args().phase]
    failures = []
    async with Client(required("DURABLE_WORKFLOW_SERVER_URL"), token=required("DURABLE_WORKFLOW_AUTH_TOKEN"),
                      namespace=required("DURABLE_WORKFLOW_NAMESPACE"), timeout=60) as client:
        for runtime in RUNTIMES:
            try:
                await phase(client, runtime)
            except Exception as error:  # name every SDK that fails, not only the first
                failures.append(f"{runtime}: {type(error).__name__}: {error}")
    if failures:
        raise SystemExit("\n".join(failures))


if __name__ == "__main__":
    asyncio.run(main())
