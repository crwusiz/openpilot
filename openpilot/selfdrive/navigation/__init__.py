"""Shared shape of a single-channel navigation frame."""
from types import SimpleNamespace

FRAME = SimpleNamespace(size=256)
FRAME.shape = (FRAME.size, FRAME.size)
FRAME.pixels = FRAME.size * FRAME.size
