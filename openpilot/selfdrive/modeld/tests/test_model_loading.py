from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, Mock, patch

from openpilot.selfdrive.modeld import helpers


class TestModelLoading(unittest.TestCase):
  def setUp(self):
    self.models = Path(self.enterContext(tempfile.TemporaryDirectory()))
    self.enterContext(patch.object(helpers, "MODELS_DIR", self.models))

  def test_model_paths_and_retargeting(self):
    context, compiler = MagicMock(), Mock()
    modules = {"openpilot.common.hardware": SimpleNamespace(AGNOS=True), "tinygrad": SimpleNamespace(Context=context),
               "tinygrad_repo.examples.openpilot.helpers": compiler}
    verified = self.models / "local" / "big_nav_driving_tinygrad.safetensors"
    with patch.dict(sys.modules, modules):
      for name, big, expected in (("driving", False, self.models / "driving_tinygrad.safetensors"),
                                  ("driving", True, self.models / "big_driving_tinygrad.safetensors"),
                                  ("driving_warp_1344x760", True, self.models / "big_driving_warp_1344x760_tinygrad.safetensors"),
                                  (verified, True, verified)):
        with self.subTest(name=name, chestnut=big):
          context.reset_mock()
          compiler.reset_mock()
          artifact = {"run": object()}
          compiler.load_artifact.return_value = artifact
          self.assertIs(helpers.load_model(name, big), artifact)
          context.assert_called_once_with(DEV="USB+AMD:LLVM" if big else "QCOM:IR3")
          compiler.load_artifact.assert_called_once_with(expected)
          if big:
            compiler.retarget.assert_called_once_with(artifact["run"])
          else:
            compiler.retarget.assert_not_called()

  def test_chestnut_requires_model_and_both_warps(self):
    paths = [self.models / f"big_{name}_tinygrad.safetensors" for name in ("driving", "driving_warp_1344x760", "driving_warp_1928x1208")]
    for path in paths:
      path.write_bytes(bytes(2048))
    self.assertTrue(helpers.chestnut_compiled())
    for path in paths:
      with self.subTest(name=path.name):
        path.unlink()
        self.assertFalse(helpers.chestnut_compiled())
        path.write_bytes(b"version https://git-lfs.github.com/spec/v1\n")
        self.assertFalse(helpers.chestnut_compiled())
        path.write_bytes(bytes(2048))
