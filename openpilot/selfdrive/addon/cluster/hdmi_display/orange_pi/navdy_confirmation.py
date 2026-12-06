"""Exchange one BlueZ pairing confirmation with the local HDMI touchscreen."""

import os
import secrets
import stat
import tempfile
import time
from contextlib import suppress
from pathlib import Path
from types import SimpleNamespace


CONFIRMATION = SimpleNamespace(
  runtime_dir=Path("/run/cluster-receiver"),
  timeout_s=30,
  prompt="navdy-pairing",
  answer="navdy-answer",
)


def _write(name, message, mode):
  temporary = None
  try:
    with tempfile.NamedTemporaryFile(mode="w", encoding="ascii", dir=CONFIRMATION.runtime_dir, delete=False) as stream:
      temporary = Path(stream.name)
      if hasattr(os, "fchmod"):
        os.fchmod(stream.fileno(), mode)
      stream.write(message)
    os.replace(temporary, CONFIRMATION.runtime_dir / name)
  finally:
    if temporary is not None:
      temporary.unlink(missing_ok=True)


def _read(name):
  try:
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
    with os.fdopen(os.open(CONFIRMATION.runtime_dir / name, flags), "rb") as stream:
      if stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
        return stream.read(128).decode("ascii").split()
  except (OSError, UnicodeError):
    pass
  return []


def new_pairing_prompt(passkey):
  token = secrets.token_hex(16)
  deadline = time.monotonic() + CONFIRMATION.timeout_s
  _write(CONFIRMATION.prompt, f"{token} {passkey:06d} {deadline}\n", 0o644)
  return token, deadline


def read_pairing_prompt():
  fields = _read(CONFIRMATION.prompt)
  if len(fields) == 3:
    token, digits, deadline = fields
    try:
      if len(token) == 32 and len(digits) == 6 and digits.isdigit() and time.monotonic() < float(deadline):
        return token, digits
    except ValueError:
      pass
  return None


def answer_pairing_prompt(token, accept):
  prompt = read_pairing_prompt()
  if prompt is None or token != prompt[0]:
    return False
  try:
    _write(CONFIRMATION.answer, f"{token} {int(accept)}\n", 0o600)
    return True
  except OSError:
    return False


def read_pairing_answer(token):
  fields = _read(CONFIRMATION.answer)
  if len(fields) == 2 and fields[0] == token and fields[1] in ("0", "1"):
    return fields[1] == "1"
  return None


def clear_pairing_prompt():
  for name in (CONFIRMATION.prompt, CONFIRMATION.answer):
    with suppress(OSError):
      (CONFIRMATION.runtime_dir / name).unlink()
