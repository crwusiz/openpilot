"""Small data objects for tests that only need part of a message or service."""
from dataclasses import make_dataclass
from functools import cache
from typing import Any


@cache
def _stub_type(names: tuple[str, ...], mutable: bool) -> type:
  # Reuse the class across frames, without retaining any test values.
  if mutable:
    return make_dataclass("MutableStub", names)
  return make_dataclass("Stub", names, frozen=True, slots=True)


def stub(**fields: Any) -> Any:
  """Provide only the requested attributes and reject accidental writes."""
  return _stub_type(tuple(fields), False)(**fields)


def mutable_stub(**fields: Any) -> Any:
  """Allow the code under test to populate or update a simulated message."""
  return _stub_type(tuple(fields), True)(**fields)
