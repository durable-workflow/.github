#!/usr/bin/env python3
"""Use a disposable Python environment for the protected parser installer checks."""

import os
from pathlib import Path
import subprocess
import sys


if __name__ == '__main__':
    runtime = Path(os.environ['RUNNER_TEMP']) / 'protected-parser-install'
    subprocess.run((sys.executable, '-I', '-m', 'venv', runtime), check=True)
    with Path(os.environ['GITHUB_PATH']).open('a', encoding='utf-8') as github_path:
        github_path.write(f'{runtime / "bin"}\n')
