"""Share transient Navdy pairing and guidance display state with the local HDMI screen."""

import os
import secrets
import stat
import tempfile
import time
from collections import deque
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True, slots=True)
class ConfirmationConfig:
  runtime_dir: Path = Path("/run/cluster-receiver")
  timeout_s: int = 30
  prompt: str = "navdy-pairing"
  answer: str = "navdy-answer"
  window_request: str = "navdy-window-request"
  window_status: str = "navdy-window-status"
  title: str = "navdy-title"
  title_timeout_s: float = 5.0
  title_samples: int = 3


CONFIRMATION = ConfirmationConfig()


def _write(name, message, mode):
  temporary = None
  try:
    with tempfile.NamedTemporaryFile(mode="w", encoding="ascii", dir=CONFIRMATION.runtime_dir, delete=False) as stream:
      temporary = Path(stream.name)
      if mode == 0o640 and hasattr(os, "fchown") and os.geteuid() == 0:
        # The bridge runs as root. Only the HDMI service group needs the guide point.
        os.fchown(stream.fileno(), -1, CONFIRMATION.runtime_dir.stat().st_gid)
      if hasattr(os, "fchmod"):
        os.fchmod(stream.fileno(), mode)
      stream.write(message)
    os.replace(temporary, CONFIRMATION.runtime_dir / name)
  finally:
    if temporary is not None:
      temporary.unlink(missing_ok=True)


def _read(name, limit=128):
  try:
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
    with os.fdopen(os.open(CONFIRMATION.runtime_dir / name, flags), "rb") as stream:
      if stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
        return stream.read(limit).decode("ascii").split()
  except (OSError, UnicodeError):
    pass
  return []


class GuidanceTitles:
  """Keep exact distances for the same point while the HUD makes the C4 round trip."""
  def __init__(self):
    self.point = None
    self.samples = deque(maxlen=CONFIRMATION.title_samples)

  def clear(self):
    self.point = None
    self.samples.clear()
    with suppress(OSError):
      (CONFIRMATION.runtime_dir / CONFIRMATION.title).unlink(missing_ok=True)

  def update(self, when, source, turn, distance, remaining, title):
    point = source, turn, title
    if self.point != point:
      self.samples.clear()
      self.point = point
    self.samples.appendleft((when, distance, remaining))
    samples = " ".join(f"{t} {d} {r}" for t, d, r in self.samples if 0 <= when - t < CONFIRMATION.title_timeout_s)
    with suppress(OSError):
      _write(CONFIRMATION.title, f"{source} {turn} {title.encode('utf-8').hex()} {samples}\n", 0o640)


def read_guidance_title(key, now):
  # Compare the exact C4 snapshot, including route distance, before associating a phone label.
  fields = _read(CONFIRMATION.title, 512)
  if 6 <= len(fields) <= 3 + 3 * CONFIRMATION.title_samples and len(fields) % 3 == 0:
    with suppress(ValueError):
      title = bytes.fromhex(fields[2]).decode("utf-8")
      if not 0 < len(title) <= 32 or not title.isprintable():
        return "", now
      source, turn = int(fields[0]), int(fields[1])
      # C4 can disambiguate a Naver left fork from the offline route. The Pi
      # stores the phone's original symbol, with the same route and step distances.
      if (source, turn) == (1, 118) and key[:2] == (1, 1064):
        turn = 1064
      for i in range(3, len(fields), 3):
        when = float(fields[i])
        if 0 <= now - when < CONFIRMATION.title_timeout_s and (source, turn, int(fields[i+1]), int(fields[i+2])) == key:
          return title, when + CONFIRMATION.title_timeout_s
  return "", now


def request_pairing_window():
  try:
    _write(CONFIRMATION.window_request, f"{secrets.token_hex(8)} {time.monotonic()}\n", 0o600)
  except OSError:
    return False
  return True


def read_window_request():
  fields = _read(CONFIRMATION.window_request)
  if len(fields) == 2 and len(fields[0]) == 16:
    with suppress(ValueError):
      return fields[0], float(fields[1])
  return "-", 0.


def report_pairing_window(request, state, until):
  with suppress(OSError):
    _write(CONFIRMATION.window_status, f"{request} {state} {until}\n", 0o644)


def read_pairing_window_status():
  request, requested_at = read_window_request()
  fields = _read(CONFIRMATION.window_status)
  if len(fields) == 3 and fields[0] == request:
    try:
      if time.monotonic() < float(fields[2]) and fields[1] in ("open", "paired", "error"):
        return fields[1]
    except ValueError:
      pass
    return ""
  if request != "-":
    age = time.monotonic() - requested_at
    if 0 <= age < CONFIRMATION.timeout_s:
      return "pending"
    if CONFIRMATION.timeout_s <= age < 2 * CONFIRMATION.timeout_s:
      return "error"
  return ""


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
