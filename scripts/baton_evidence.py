"""Compatibility import for the production standard-library evidence gate."""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "lib"))
import baton_memory_evidence as _implementation
sys.modules[__name__] = _implementation
