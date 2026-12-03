"""Observe the package in the same isolated interpreter as the fixture."""

from importlib.metadata import distribution
import json


def installed_identity():
    sdk = distribution("durable-workflow")
    origin = json.loads(sdk.read_text("direct_url.json") or "{}")
    return {"version": sdk.version, "editable": origin.get("dir_info", {}).get("editable", False)}


if __name__ == "__main__":
    print(json.dumps(installed_identity()))
