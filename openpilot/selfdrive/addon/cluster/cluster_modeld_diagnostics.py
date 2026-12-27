"""Extract only known modeld fallback errors from newly received error logs."""

import json
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType


@dataclass(frozen=True, slots=True)
class ModeldConfig:
  max_record_bytes: int = 64 * 1024
  max_traceback_bytes: int = 2 * 1024
  max_created_s: float = 1e12
  pid_limit: int = 1 << 31
  traceback_header: str = "Traceback (most recent call last):\n"
  exception_line: re.Pattern[str] = re.compile(r"([A-Za-z_][A-Za-z0-9_.]{0,127})(?::.*)?")
  failures: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({
    "big model load failed": "load_exception",
    "big model load failed, cycling onroad to retry": "load_retry",
    "big model failed, fall back to small": "run_fallback",
  }))


MODELD = ModeldConfig()


def _exception_fields(value):
  # SwagFormatter.formatException supplies this exact traceback header. Do
  # not copy arbitrary strings from an unrelated/malformed exc_info field.
  if not isinstance(value, str) or not value.startswith(MODELD.traceback_header):
    return {}
  encoded = value.encode("utf-8", errors="replace")
  truncated = len(encoded) > MODELD.max_traceback_bytes
  if truncated:
    heading = MODELD.traceback_header.encode("ascii") + b"[Earlier traceback omitted]\n"
    encoded = heading + encoded[-(MODELD.max_traceback_bytes - len(heading)):]
  result = {"traceback": encoded.decode("utf-8", errors="ignore"), "traceback_truncated": truncated}
  for line in reversed(value.splitlines()):
    match = MODELD.exception_line.fullmatch(line)
    if match and (":" in line or match[1].endswith(("Error", "Exception", "Fault", "Timeout"))):
      result["exception_type"] = match[1]
      break
  return result


def parse_modeld_failure(record):
  """Return bounded evidence, without treating a model fault as display load.

  errorLogMessage contains SwagFormatter JSON, not the file formatter's typed
  fields. The big-model loader logs from another thread, whose thread-local
  daemon may be absent; filename/module remain available in that case.
  """
  if not isinstance(record, str) or len(record) > MODELD.max_record_bytes or "big model" not in record:
    return None
  try:
    if len(record.encode("utf-8")) > MODELD.max_record_bytes:
      return None
    data = json.loads(record)
  except (ValueError, TypeError, RecursionError, UnicodeError):
    return None
  if not isinstance(data, dict) or not isinstance(data.get("msg"), str) or data["msg"] not in MODELD.failures:
    return None
  context = data.get("ctx")
  if (data.get("filename") != "modeld.py" or data.get("module") != "modeld" or not isinstance(context, dict)
      or ("daemon" in context and context["daemon"] != "modeld")):
    return None
  result = {"event": "modeld_failure", "failure_kind": MODELD.failures[data["msg"]], "message": data["msg"]}
  created = data.get("created")
  if type(created) in (int, float) and 0 <= created <= MODELD.max_created_s and math.isfinite(created):
    result["created"] = created
  process = data.get("process")
  if type(process) is int and 0 < process < MODELD.pid_limit:
    result["process"] = process
  result.update(_exception_fields(data.get("exc_info")))
  return result
