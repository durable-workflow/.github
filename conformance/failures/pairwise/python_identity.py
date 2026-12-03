"""Observe the package in the same isolated interpreter as the fixture."""

from importlib.metadata import distribution
import json


def installed_identity():
    sdk = distribution("durable-workflow")
    return {"version": sdk.version, "index_install": sdk.read_text("direct_url.json") is None}


if __name__ == "__main__":
    print(json.dumps(installed_identity()))
