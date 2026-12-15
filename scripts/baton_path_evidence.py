"""Compatibility import for the production file-location evidence recognizer."""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "lib"))
import baton_memory_path_evidence as _implementation
sys.modules[__name__] = _implementation
