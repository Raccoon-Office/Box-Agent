"""Contextual Fact/Observation learning with MemSense (explicit opt-in)."""

from .bootstrap import create_runtime
from .config import SelfEvolveConfig

__all__ = ["SelfEvolveConfig", "create_runtime"]
