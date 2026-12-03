"""Observe the package in the same isolated interpreter as the fixture."""

from hashlib import sha256
from importlib.metadata import distribution
from importlib.util import find_spec
import json
from pathlib import Path


def source_digest(root):
    files = {}
    for path in root.rglob("*"):
        relative = path.relative_to(root)
        if "__pycache__" in relative.parts:
            continue
        if path.is_symlink():
            raise ValueError("installed Python sources must be regular files")
        if path.is_file():
            files[relative.as_posix()] = sha256(path.read_bytes()).hexdigest()
    manifest = "".join(f"{name}\0{digest}\n" for name, digest in sorted(files.items()))
    return sha256(manifest.encode()).hexdigest()


def installed_identity():
    sdk = distribution("durable-workflow")
    root = Path(sdk.locate_file("durable_workflow")).resolve(strict=True)
    if Path(find_spec("durable_workflow").origin).resolve() != root / "__init__.py":
        raise ValueError("Python imports the SDK from outside the installed distribution")
    return {"version": sdk.version, "index_install": sdk.read_text("direct_url.json") is None,
            "sources_sha256": source_digest(root)}


if __name__ == "__main__":
    print(json.dumps(installed_identity()))
