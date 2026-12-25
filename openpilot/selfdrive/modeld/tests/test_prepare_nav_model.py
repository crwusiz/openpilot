import hashlib
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import call, patch
from urllib.error import URLError

from openpilot.selfdrive.modeld import prepare_nav_model as nav


class TestPrepareNavModel(unittest.TestCase):
  def setUp(self):
    self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
    self.source = self.root / "model.onnx"
    self.source.write_bytes(b"pinned model")
    self.cache = self.root / "models" / "big_nav_driving_supercombo.onnx"
    self.output = self.root / nav.DEFAULT_OUTPUT.name
    self.output.write_bytes(b"previous")
    self.enterContext(patch.multiple(nav, DEFAULT_OUTPUT=self.output, TINYGRAD_DIR=self.root, ONNX_CACHE=self.cache,
                                     ONNX_SIZE=self.source.stat().st_size, ONNX_SHA256=hashlib.sha256(self.source.read_bytes()).hexdigest()))
    self.download = self.enterContext(patch.object(nav.urllib.request, "urlopen", side_effect=AssertionError("Unexpected network request")))
    self.device = self.enterContext(patch.object(nav, "_check_device"))
    self.compiler = self.root / "examples/openpilot/compile_onnx.py"
    self.compiler.parent.mkdir(parents=True)
    self.compiler.write_text("""
import os, sys
from pathlib import Path
assert os.environ["DEV"] == "USB+AMD:LLVM" and os.environ["GMMU"] == "0"
assert Path(sys.argv[2]).name == "big_nav_driving_tinygrad.safetensors"
assert sys.argv[3:] == ["--retargetable", "--benchmark-runs", "1"]
assert Path(sys.argv[1]).read_bytes() == b"pinned model"
Path(sys.argv[2]).write_bytes(b"compiled" * 200)
""")

  def test_local_build_and_invalidation(self):
    self.assertEqual(nav.prepare_nav_model(self.source), self.output)
    self.assertEqual(self.cache.read_bytes(), self.source.read_bytes())
    self.source.unlink()
    self.assertEqual(nav.verified_nav_model_path(), self.output)
    self.assertTrue(self.output.with_suffix(".safetensors.json").is_file())
    self.output.write_bytes(b"tampered" * 200)
    with self.assertRaisesRegex(ValueError, "checksum"):
      nav.verified_nav_model_path()
    self.output.write_bytes(b"compiled" * 200)
    self.compiler.write_text(self.compiler.read_text() + "\n# updated compiler\n")
    with self.assertRaisesRegex(ValueError, "tinygrad"):
      nav.verified_nav_model_path()
    nav.prepare_nav_model()
    self.assertEqual(nav.verified_nav_model_path(), self.output)
    self.download.assert_not_called()

  def test_legacy_manifest_cannot_validate_new_build(self):
    nav.prepare_nav_model(self.source)
    self.output.with_suffix(".safetensors.json").rename(self.output.with_suffix(".pkl.json"))
    with self.assertRaises(FileNotFoundError):
      nav.verified_nav_model_path()

  def test_download_once_and_rebuild_from_cache(self):
    self.download.side_effect = [io.BytesIO(self.source.read_bytes())]
    nav.prepare_nav_model()
    self.assertEqual(self.cache.read_bytes(), self.source.read_bytes())
    self.output.unlink()
    nav.prepare_nav_model()
    self.download.assert_called_once_with(nav.ONNX_URL, timeout=60)
    self.assertEqual(nav.verified_nav_model_path(), self.output)

  def test_corrupt_cache_is_replaced_only_after_verification(self):
    self.cache.parent.mkdir()
    self.cache.write_bytes(b"wrong model!")  # Same size as the pinned file.
    self.download.side_effect = [io.BytesIO(self.source.read_bytes())]
    nav.prepare_nav_model()
    self.download.assert_called_once_with(nav.ONNX_URL, timeout=60)
    self.assertEqual(self.cache.read_bytes(), self.source.read_bytes())
    self.assertEqual(nav.verified_nav_model_path(), self.output)

  def test_release_failure_falls_back_to_pinned_hugging_face_model(self):
    for failure in (URLError("unavailable"), io.BytesIO(b"wrong model!")):
      with self.subTest(failure=failure):
        self.cache.unlink(missing_ok=True)
        self.download.reset_mock()
        self.download.side_effect = [failure, io.BytesIO(self.source.read_bytes())]
        nav.prepare_nav_model()
        self.assertEqual(self.download.call_args_list, [call(nav.ONNX_URL, timeout=60), call(nav.HF_URL, timeout=60)])
        self.assertEqual(self.cache.read_bytes(), self.source.read_bytes())
        self.assertEqual(nav.verified_nav_model_path(), self.output)

  def test_failed_downloads_leave_cache_and_build_untouched(self):
    self.cache.parent.mkdir()
    self.cache.write_bytes(b"older model")
    self.download.side_effect = [io.BytesIO(b"partial"), io.BytesIO(b"wrong model!")]
    with patch.object(nav, "_compile") as compile_model, self.assertRaises((RuntimeError, ValueError, OSError)):
      nav.prepare_nav_model()
    self.assertEqual(self.download.call_args_list, [call(nav.ONNX_URL, timeout=60), call(nav.HF_URL, timeout=60)])
    compile_model.assert_not_called()
    self.assertEqual(self.cache.read_bytes(), b"older model")
    self.assertEqual(list(self.cache.parent.iterdir()), [self.cache])
    self.assertEqual(self.output.read_bytes(), b"previous")
    self.assertFalse(list(self.root.glob(".nav-*")))

  def test_bad_source_preserves_existing_build(self):
    self.cache.parent.mkdir()
    self.cache.write_bytes(self.source.read_bytes())
    for data in (b"bad", b"wrong model!", b"pinned model plus extra"):
      with self.subTest(data=data), patch.object(nav, "_compile") as compile_model:
        self.source.write_bytes(data)
        with self.assertRaises(ValueError):
          nav.prepare_nav_model(self.source)
        compile_model.assert_not_called()
        self.assertEqual(self.cache.read_bytes(), b"pinned model")
        self.assertEqual(self.output.read_bytes(), b"previous")
        self.assertFalse(list(self.root.glob(".nav-*")))
    self.download.assert_not_called()

  def test_failed_compile_preserves_existing_build(self):
    compiler = self.compiler.read_text()
    self.compiler.write_text("raise SystemExit(2)")
    self.download.side_effect = [io.BytesIO(self.source.read_bytes())]
    with self.assertRaises(subprocess.CalledProcessError):
      nav.prepare_nav_model()
    self.assertEqual(self.output.read_bytes(), b"previous")
    self.compiler.write_text(compiler)
    nav.prepare_nav_model()
    self.download.assert_called_once_with(nav.ONNX_URL, timeout=60)
    self.assertEqual(nav.verified_nav_model_path(), self.output)

  def test_no_download_onroad(self):
    self.device.side_effect = RuntimeError("onroad")
    with self.assertRaisesRegex(RuntimeError, "onroad"):
      nav.prepare_nav_model()
    self.download.assert_not_called()

  def test_auto_only_builds_once_and_reuses_cache_after_runtime_update(self):
    self.download.side_effect = [io.BytesIO(self.source.read_bytes())]
    stages = []
    self.assertEqual(nav.prepare_nav_model(progress=stages.append), self.output)
    self.assertEqual(set(stages), {"checking", "downloading", "compiling", "installing"})
    stages.clear()
    with patch.object(nav, "_compile") as compiler:
      self.assertEqual(nav.prepare_nav_model(progress=stages.append), self.output)
      self.assertEqual(stages, ["checking"])
      compiler.assert_not_called()
    self.compiler.write_text(self.compiler.read_text() + "\n# updated compiler\n")
    self.assertEqual(nav.prepare_nav_model(progress=stages.append), nav.verified_nav_model_path())
    self.assertIn("compiling", stages)
    self.download.assert_called_once_with(nav.ONNX_URL, timeout=60)

  def test_auto_interrupted_during_transfer_or_before_install(self):
    self.download.side_effect = [io.BytesIO(self.source.read_bytes()) for _ in range(2)]
    for stage in ("downloading", "installing"):
      stages = []
      def interrupt(current, stage=stage, stages=stages):
        stages.append(current)
        if current == stage and (current != "downloading" or stages.count("downloading") == 2):
          raise RuntimeError("interrupted")

      with self.assertRaisesRegex(RuntimeError, "interrupted"):
        nav.prepare_nav_model(progress=interrupt)
      self.assertEqual(self.output.read_bytes(), b"previous")
      self.assertEqual(self.cache.exists(), stage == "installing")
      self.assertFalse(list(self.root.rglob(".nav-*")))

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
    # tinygrad stores the input specifications as JSON in the safetensors header.
    loaded = json.loads(json.dumps(jits))
    nav.validate_nav_model(loaded)
    for name, spec in (("nav_map", [[1, 1, 128, 256], "float32", "AMD"]), ("nav_map", [[1, 1, 256, 256], "uint8", "AMD"]),
                       ("navigation", [[1, 46], "float32", "AMD"]), ("navigation", [[1, 47], "float32", "QCOM"])):
      with self.subTest(name=name, spec=spec), self.assertRaises(ValueError):
        nav.validate_nav_model({**loaded, "input_specs": {**loaded["input_specs"], name: spec}})
    for invalid in ({"metadata": {"metadata": {"model_checkpoint": "old"}}}, {"metadata": {}}, {"input_specs": {"nav_map": specs["nav_map"]}}):
      with self.subTest(invalid=invalid), self.assertRaises(ValueError):
        nav.validate_nav_model({**loaded, **invalid})
