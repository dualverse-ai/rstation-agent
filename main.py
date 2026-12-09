#!/usr/bin/env python3
"""Entry point retained for existing workspace helpers and controllers."""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent / 'src'))
import launcher

if __name__ == '__main__':
    launcher.main()
else:
    sys.modules[__name__] = launcher
