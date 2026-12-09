#!/usr/bin/env python3
"""Compatibility entry point for the source module."""
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
import runpy
import sys

SOURCE = Path(__file__).resolve().parent / "src"
MODULE = SOURCE / "controller_upgrade.py"
sys.path.insert(0, str(SOURCE))

if __name__ == "__main__":
    runpy.run_path(str(MODULE), run_name="__main__")
else:
    SPEC = spec_from_file_location(__name__, MODULE)
    MODULE_OBJECT = module_from_spec(SPEC)
    sys.modules[__name__] = MODULE_OBJECT
    SPEC.loader.exec_module(MODULE_OBJECT)
