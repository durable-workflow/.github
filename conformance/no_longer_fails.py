"""A listed failure that a version no longer has."""
import json
from pathlib import Path

TUPLE = Path(__file__).resolve().parent / "polyglot/qualified-artifact-tuple.json"
# release_suites.py looks for the notices with this title.
TITLE = "No longer fails"


def is_mistake(sdk: str, what: str) -> bool:
    """Says that the entry has to go. For a published version the list is wrong, and the run has to fail.

    An unpublished version can only have fixed it. The entry still counts for the published one, and goes with its pin.
    """
    unpublished = json.loads(TUPLE.read_text()).get("unpublished") == sdk
    print((f"::notice title={TITLE}::" if unpublished else "") + f"{sdk}, {what} passes: remove it from the list of known failures", flush=True)
    return not unpublished
