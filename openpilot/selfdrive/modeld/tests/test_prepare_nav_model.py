import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from openpilot.selfdrive.modeld import prepare_nav_model as nav


class TestPrepareNavModel(unittest.TestCase):
  def setUp(self):
    self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
    self.source = self.root / nav.DEFAULT_SOURCE.name
    self.source.write_bytes(b"pinned model")
    self.output = self.root / nav.DEFAULT_OUTPUT.name
    self.output.write_bytes(b"previous")
    self.stages = []
    self.enterContext(patch.multiple(nav, DEFAULT_OUTPUT=self.output, SAVED_OUTPUT=None, PREVIOUS_OUTPUT=None,
                                     TINYGRAD_DIR=self.root, DEFAULT_SOURCE=self.source,
                                     ONNX_SIZE=self.source.stat().st_size, ONNX_SHA256=hashlib.sha256(self.source.read_bytes()).hexdigest()))
    self.compiler = self.root / "examples/openpilot/compile_onnx.py"
    self.compiler.parent.mkdir(parents=True)
    self.compiler.write_text("""
import os, sys, json
from pathlib import Path
assert os.environ["DEV"] == "USB+AMD:LLVM" and os.environ["GMMU"] == "0"
assert sys.stdout.write_through
assert Path(sys.argv[2]).name == "big_nav_driving_tinygrad.safetensors"
assert sys.argv[3:] == ["--retargetable", "--benchmark-runs", "1"]
assert Path(sys.argv[1]).read_bytes() == b"pinned model"
metadata = {"metadata": {"model_checkpoint": "test_checkpoint"}}
specs = {"nav_map": [[1, 1, 256, 256], "float32", "AMD"], "navigation": [[1, 47], "float32", "AMD"]}
header = json.dumps({"__metadata__": {"jit": "jit", "metadata": json.dumps(metadata), "input_specs": json.dumps(specs)}}).encode()
Path(sys.argv[2]).write_bytes(len(header).to_bytes(8, "little") + header + bytes(2048))
""".replace("test_checkpoint", nav.CHECKPOINT))

  def build(self, source=None):
    return nav.prepare_nav_model(source, progress=self.stages.append)

  def test_offline_build_and_reuse(self):
    with patch("urllib.request.urlopen", side_effect=AssertionError("N16 must be usable offline")):
      self.assertEqual(self.build(), self.output)
    self.assertEqual(list(dict.fromkeys(stage for stage in self.stages if stage != "testing")),
                     ["checking", "source", "compiling", "verifying", "installing"])
    self.assertEqual(self.source.read_bytes(), b"pinned model")
    self.assertEqual(nav.verified_nav_model_path(), self.output)
    self.assertTrue(self.output.with_suffix(".safetensors.json").is_file())
    self.source.unlink()
    self.stages.clear()
    with patch.object(nav, "_compile", side_effect=AssertionError("Unnecessary rebuild")):
      self.assertEqual(self.build(), self.output)
    self.assertEqual(self.stages, ["checking"])

  def test_local_build_and_invalidation(self):
    self.build()
    good = self.output.read_bytes()
    self.output.write_bytes(good[:-1] + b"!")
    with self.assertRaisesRegex(ValueError, "checksum"):
      nav.verified_nav_model_path()
    self.build()
    self.assertEqual(self.output.read_bytes(), good)
    self.compiler.write_text(self.compiler.read_text() + "\n# updated compiler\n")
    with self.assertRaisesRegex(ValueError, "tinygrad"):
      nav.verified_nav_model_path()
    self.build()
    self.assertEqual(nav.verified_nav_model_path(), self.output)
    self.assertEqual(self.stages.count("installing"), 3)

  def test_legacy_manifest_cannot_validate_new_build(self):
    self.build()
    self.output.with_suffix(".safetensors.json").rename(self.output.with_suffix(".pkl.json"))
    with self.assertRaises(FileNotFoundError):
      nav.verified_nav_model_path()
    self.build()
    self.assertEqual(nav.verified_nav_model_path(), self.output)

  def test_verified_c4_build_survives_a_checkout_replacement(self):
    saved = self.root / "cache" / self.output.name
    with patch.object(nav, "SAVED_OUTPUT", saved):
      self.build()
      self.assertTrue(saved.samefile(self.output))
      self.output.unlink()
      nav._manifest_path(self.output).unlink()
      with patch.object(nav, "_compile", side_effect=AssertionError("Should restore without compiling")):
        self.build()
        self.assertEqual(nav.verified_nav_model_path(), self.output)
        self.assertTrue(saved.samefile(self.output))
        self.assertTrue(nav._manifest_path(saved).samefile(nav._manifest_path(self.output)))
        self.assertEqual(self.stages[-1], "restoring")

  def test_first_update_recovers_previous_checkout_and_seeds_cache(self):
    self.build()
    previous = self.root / "old_openpilot" / self.output.name
    previous.parent.mkdir()
    self.output.rename(previous)
    nav._manifest_path(self.output).rename(nav._manifest_path(previous))
    saved = self.root / "cache" / self.output.name
    self.source.unlink()
    with patch.multiple(nav, SAVED_OUTPUT=saved, PREVIOUS_OUTPUT=previous), patch.object(nav, "_compile", side_effect=AssertionError):
      self.stages.clear()
      self.assertEqual(self.build(), self.output)
      self.assertEqual(self.stages, ["checking", "recovering"])
      self.assertTrue(self.output.samefile(previous))
      self.assertTrue(self.output.samefile(saved))
      self.assertTrue(nav._manifest_path(self.output).samefile(nav._manifest_path(saved)))
      previous.unlink()
      nav._manifest_path(previous).unlink()
      self.assertEqual(nav.verified_nav_model_path(), self.output)

  def test_reject_incompatible_previous_checkout(self):
    previous = self.root / "old_openpilot" / self.output.name
    with patch.object(nav, "SAVED_OUTPUT", previous):
      self.build()
    self.output.unlink()
    self.compiler.write_text(self.compiler.read_text() + "\n# different tinygrad\n")
    with patch.object(nav, "PREVIOUS_OUTPUT", previous):
      self.stages.clear()
      self.build()
      self.assertIn("recovering", self.stages)
      self.assertIn("compiling", self.stages)
      self.assertFalse(self.output.samefile(previous))
      self.assertEqual(nav.verified_nav_model_path(), self.output)

  def test_corrupt_or_incompatible_previous_build_is_never_restored(self):
    saved = self.root / "cache" / self.output.name
    with patch.object(nav, "SAVED_OUTPUT", saved):
      self.build()
      self.output.unlink()
      saved.write_bytes(saved.read_bytes()[:-1] + b"!")
      self.build()
      self.assertEqual(nav.verified_nav_model_path(), self.output)
      self.output.unlink()
      self.compiler.write_text(self.compiler.read_text() + "\n# different runtime\n")
      self.build()
      self.assertEqual(nav.verified_nav_model_path(), self.output)
      self.assertEqual(self.stages.count("installing"), 3)

  def test_unsupported_hard_links_do_not_break_local_loading(self):
    saved = self.root / "cache" / self.output.name
    with patch.object(nav, "SAVED_OUTPUT", saved), patch.object(nav.os, "link", side_effect=OSError("unsupported")):
      self.build()
      self.assertEqual(nav.verified_nav_model_path(), self.output)
      self.assertFalse(saved.exists())

  def test_missing_or_bad_bundled_onnx_never_starts_compiler(self):
    self.source.unlink()
    for data in (None, b"version https://git-lfs.github.com/spec/v1\n", b"bad", b"wrong model!", b"pinned model plus extra"):
      with self.subTest(data=data), patch.object(nav, "_compile") as compile_model:
        if data:
          self.source.write_bytes(data)
        with self.assertRaisesRegex(nav.InvalidSource, "Git LFS"):
          self.build()
        compile_model.assert_not_called()
        self.assertEqual(self.output.read_bytes(), b"previous")
        self.assertFalse(list(self.root.glob(".nav-*")))

  def test_explicit_source_is_verified_in_place(self):
    source = self.source.rename(self.root / "other.onnx")
    self.assertEqual(self.build(source), self.output)
    self.assertFalse(self.source.exists())
    self.assertEqual(source.read_bytes(), b"pinned model")

  def test_compile_failure_preserves_existing_build(self):
    compiler = self.compiler.read_text()
    for code in ("raise SystemExit(2)", compiler.replace(nav.CHECKPOINT, "wrong"), compiler.replace("json.dumps(specs)", "None"),
                 compiler + "\nPath(sys.argv[2]).write_bytes(b'x' * 2000)"):
      with self.subTest(code=code[:32]):
        self.compiler.write_text(code)
        with self.assertRaises((subprocess.CalledProcessError, ValueError)):
          self.build()
        self.assertEqual(self.output.read_bytes(), b"previous")
        self.assertFalse(list(self.root.glob(".nav-*")))
        self.assertFalse(self.output.with_suffix(".safetensors.json").exists())

  def test_compiler_failure_keeps_only_the_stderr_tail(self):
    self.compiler.write_text("import sys\nsys.stderr.write('x' * 100000)\nraise RuntimeError('PCIe link not up')")
    with self.assertRaises(subprocess.CalledProcessError) as error:
      self.build()
    self.assertIn("PCIe link not up", error.exception.stderr)
    self.assertLessEqual(len(error.exception.stderr), 8192)
    self.assertEqual(self.output.read_bytes(), b"previous")

  def test_interruption_before_publish_preserves_installed_files(self):
    for stage in ("source", "compiling", "verifying", "installing"):
      def interrupt(current, stage=stage):
        if current == stage:
          raise RuntimeError("interrupted")

      with self.subTest(stage=stage), self.assertRaisesRegex(RuntimeError, "interrupted"):
        nav.prepare_nav_model(progress=interrupt)
      self.assertEqual(self.output.read_bytes(), b"previous")
      self.assertFalse(list(self.root.rglob(".nav-*")))

  def test_cancel_during_compilation_kills_child(self):
    def interrupt(stage):
      if stage == "compiling":
        if self.stages:
          raise RuntimeError("power lost")
        self.stages.append(stage)

    with patch.object(subprocess, "Popen") as popen:
      worker = popen.return_value.__enter__.return_value
      worker.poll.return_value = None
      worker.wait.side_effect = subprocess.TimeoutExpired("compiler", 0.25)
      with self.assertRaisesRegex(RuntimeError, "power lost"):
        nav.prepare_nav_model(progress=interrupt)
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
