"""Compatibility import for standard-library planning and independent scoring."""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "lib"))
import baton_memory_rerank as _implementation
sys.modules[__name__] = _implementation
