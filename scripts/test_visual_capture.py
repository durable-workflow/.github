#!/usr/bin/env python3
"""Install locked browser dependencies and run the existing visual capture checks."""

from pathlib import Path
import subprocess


if __name__ == '__main__':
    root = Path(__file__).resolve().parents[1]
    subprocess.run(('npm', 'ci', '--ignore-scripts'), cwd=root, check=True)
    subprocess.run(('npm', 'run', 'test:visual-capture'), cwd=root, check=True)
