from unittest.mock import Mock, patch

from openpilot.common.testing import mutable_stub
from openpilot.selfdrive.modeld.modeld import ModelState


def test_route_boundary_uses_zero_inputs_for_one_inference_only():
  names = ('state_map_features_q', 'state_navigation_features_q')
  history = {name: Mock() for name in (*names, 'state_img_q', 'state_feat_q', 'state_desire_q', 'navigation', 'nav_map')}
  model = mutable_stub(route_id=0, input_queues=history.copy(), empty_route_queues={name: Mock() for name in names},
                       outputs={'next_' + name: Mock() for name in names}, run_model=Mock())

  # Exercise loss, repeated loss, restoration, and a direct switch to another route.
  previous = 0
  with patch('openpilot.selfdrive.modeld.modeld.Tensor', side_effect=AssertionError("allocated an input during inference")):
    for route in (0, 1, 1, 0, 0, 1, 2, 1, 1):
      ModelState._run_network(model, route)
      passed = model.run_model.call_args.kwargs
      assert passed['output_buffers'] is model.outputs
      assert model.input_queues == history
      for name, buffer in history.items():
        expected = model.empty_route_queues[name] if name in names and route != previous else buffer
        assert passed[name] is expected
        buffer._buffer.assert_not_called()
      previous = route
