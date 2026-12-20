import hashlib
import io
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from openpilot.selfdrive.modeld import prepare_nav_model as nav


class TestPrepareNavModel(unittest.TestCase):
  def setUp(self):
    self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
    self.source = self.root / "model.onnx"
    self.source.write_bytes(b"pinned model")
    self.output = self.root / "big_nav_driving_tinygrad.pkl"
    self.output.write_bytes(b"previous")
    self.enterContext(patch.multiple(nav, DEFAULT_OUTPUT=self.output, TINYGRAD_DIR=self.root, ONNX_SIZE=self.source.stat().st_size,
                                     ONNX_SHA256=hashlib.sha256(self.source.read_bytes()).hexdigest()))
    self.device = self.enterContext(patch.object(nav, "_check_device"))
    self.compiler = self.root / "examples/openpilot/compile_onnx.py"
    self.compiler.parent.mkdir(parents=True)
    self.compiler.write_text("""
import os, sys
from pathlib import Path
assert os.environ["DEV"] == "USB+AMD:LLVM" and os.environ["GMMU"] == "0"
assert sys.argv[3:] == ["--out-of-band", "--retargetable", "--benchmark-runs", "1"]
assert Path(sys.argv[1]).read_bytes() == b"pinned model"
Path(sys.argv[2]).write_bytes(b"compiled" * 200)
""")

  def test_local_build_and_invalidation(self):
    with patch.object(nav.urllib.request, "urlopen", side_effect=AssertionError):
      self.assertEqual(nav.prepare_nav_model(self.source), self.output)
    self.assertEqual(nav.verified_nav_model_path(), self.output)
    self.output.write_bytes(b"tampered" * 200)
    with self.assertRaisesRegex(ValueError, "checksum"):
      nav.verified_nav_model_path()
    self.output.write_bytes(b"compiled" * 200)
    self.compiler.write_text("# updated compiler")
    with self.assertRaisesRegex(ValueError, "tinygrad"):
      nav.verified_nav_model_path()

  def test_download(self):
    with patch.object(nav.urllib.request, "urlopen", return_value=io.BytesIO(self.source.read_bytes())) as download:
      nav.prepare_nav_model()
    download.assert_called_once_with(nav.ONNX_URL, timeout=60)
    self.assertEqual(nav.verified_nav_model_path(), self.output)

  def test_bad_source_preserves_existing_build(self):
    for data in (b"bad", b"wrong model!", b"pinned model plus extra"):
      with self.subTest(data=data), patch.object(nav, "_compile") as compile_model:
        self.source.write_bytes(data)
        with self.assertRaises(ValueError):
          nav.prepare_nav_model(self.source)
        compile_model.assert_not_called()
        self.assertEqual(self.output.read_bytes(), b"previous")
        self.assertFalse(list(self.root.glob(".nav-*")))

  def test_failed_compile_preserves_existing_build(self):
    self.compiler.write_text("raise SystemExit(2)")
    with self.assertRaises(subprocess.CalledProcessError):
      nav.prepare_nav_model(self.source)
    self.assertEqual(self.output.read_bytes(), b"previous")

  def test_no_download_onroad(self):
    self.device.side_effect = RuntimeError("onroad")
    with patch.object(nav.urllib.request, "urlopen") as download, self.assertRaisesRegex(RuntimeError, "onroad"):
      nav.prepare_nav_model()
    download.assert_not_called()

  def test_onroad_stops_compiler(self):
    self.device.side_effect = [None, None, RuntimeError("onroad")]
    with patch.object(subprocess, "Popen") as popen:
      worker = popen.return_value.__enter__.return_value
      worker.poll.return_value = None
      worker.wait.side_effect = subprocess.TimeoutExpired("compiler", 0.5)
      with self.assertRaisesRegex(RuntimeError, "onroad"):
        nav.prepare_nav_model(self.source)
      worker.kill.assert_called_once()
    self.assertEqual(self.output.read_bytes(), b"previous")

  def test_model_contract(self):
    specs = {"nav_map": ((1, 1, 256, 256), "float32", "AMD"), "navigation": ((1, 47), "float32", "AMD")}
    metadata = {"model_checkpoint": nav.CHECKPOINT}
    jits = {"metadata": {"metadata": metadata}, "input_specs": specs}
    nav.validate_nav_model(jits)
    with self.assertRaises(ValueError):
      nav.validate_nav_model({**jits, "metadata": {"metadata": {"model_checkpoint": "old"}}})
    with self.assertRaises(ValueError):
      nav.validate_nav_model({**jits, "input_specs": {**specs, "navigation": ((1, 47), "float32", "QCOM")}})
