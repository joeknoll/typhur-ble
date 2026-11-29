"""Load the integration's HA-independent modules straight from their files.

zstd.py and protocol.py don't import Home Assistant, so the tests run with
plain pytest on Python 3.12 or newer:  python -m pytest tests/
"""

from __future__ import annotations

import importlib.util
import pathlib
import sys

PACKAGE = pathlib.Path(__file__).parents[1] / "custom_components" / "typhur_ble"
FIXTURES = pathlib.Path(__file__).parent / "fixtures"


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, PACKAGE / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


zstd = _load("zstd")
protocol = _load("protocol")
