import sys
import time
from pathlib import Path

MODELS_DIR = Path(__file__).resolve().parent / 'models'


def model_path(name: str, chestnut: bool = False) -> Path:
  prefix = 'big_' if chestnut else ''
  return MODELS_DIR / f'{prefix}{name}_tinygrad.safetensors'

def load_model(name: str | Path, chestnut: bool = False):
  """Load a bundled model by name or an already verified local artifact by path."""
  from openpilot.common.hardware import AGNOS
  from tinygrad import Context
  device = 'USB+AMD:LLVM' if chestnut else 'QCOM:IR3' if AGNOS else 'METAL' if sys.platform == 'darwin' else 'CPU:LLVM'
  with Context(DEV=device):
    from tinygrad_repo.examples.openpilot.helpers import load_artifact, retarget
    artifact = load_artifact(name if isinstance(name, Path) else model_path(name, chestnut))
    if chestnut:
      retarget(artifact['run'])
    return artifact

def chestnut_present() -> bool:
  from openpilot.common.hardware.usb import CHESTNUT_USB_PRODUCT, USB_DEVICES_PATH, is_chestnut_usb_id
  for d in USB_DEVICES_PATH.glob("*"):
    try:
      usb_id = (int((d / "idVendor").read_text(), 16), int((d / "idProduct").read_text(), 16))
      product = (d / "product").read_text().strip()
      if is_chestnut_usb_id(*usb_id) and product == CHESTNUT_USB_PRODUCT:
        return True
    except Exception:
      pass
  return False

def wait_for_chestnut(timeout: float = 10.) -> None:
  # the cable is detected before chestnut enumerates
  st = time.monotonic()
  while not chestnut_present():
    if time.monotonic() - st > timeout:
      raise TimeoutError("chestnut did not enumerate")
    time.sleep(0.1)

def chestnut_compiled() -> bool:
  # Any of the three files may still be a Git LFS pointer.
  paths = (model_path(name, chestnut=True) for name in ('driving', 'driving_warp_1344x760', 'driving_warp_1928x1208'))
  return all(path.is_file() and path.stat().st_size > 1024 for path in paths)
