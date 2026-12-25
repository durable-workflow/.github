"""Builds the Server from a checkout for the operator-event check, or loads the image that another job built.

python3 -I conformance/operator-events/server_image.py build|load
"""
import subprocess
import sys

IMAGE = "operator-events-server:built"
ARCHIVE = "build/server/server.tar"
COMMANDS = {
    "build": (
        ("docker", "build", "--file", "build/server/source/Dockerfile.native", "--tag", IMAGE, "build/server/source"),
        ("docker", "save", "--output", ARCHIVE, IMAGE),
    ),
    "load": (("docker", "load", "--input", ARCHIVE),),
}

if __name__ == "__main__":
    for command in COMMANDS[sys.argv[1]]:
        subprocess.run(command, check=True)
