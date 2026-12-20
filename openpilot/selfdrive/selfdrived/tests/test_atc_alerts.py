import pytest

from opendbc.car.structs import car
from openpilot.cereal import log, messaging
from openpilot.selfdrive.selfdrived import events
from scripts.add import events_ko


@pytest.mark.parametrize("language,manual,left,right", [
  (events, "Steer Unavailable while Turning", "ATC left turn · Check traffic", "ATC right turn · Check traffic"),
  (events_ko, "방향지시등 동작중에는 핸들을 잡아주세요", "ATC 좌회전 · 주변을 확인하세요", "ATC 우회전 · 주변을 확인하세요"),
])
def test_turning_indicator_warning(language, manual, left, right):
  sm = messaging.SubMaster(['modelV2'])
  sm.valid['modelV2'] = sm.alive['modelV2'] = True
  model = log.ModelDataV2.new_message()
  sm.data['modelV2'] = model
  warning = language.EVENTS[language.EventName.turningIndicatorOn][language.ET.WARNING]

  def text():
    alert = warning(car.CarParams.new_message(), car.CarState.new_message(), sm, True, 0, None)
    assert alert.alert_size == language.AlertSize.small
    assert alert.visual_alert == language.VisualAlert.steerRequired
    return alert.alert_text_1

  assert text() == manual
  model.meta.navModel = model.meta.navMapValid = True
  model.meta.navCommand = 15
  assert text() == manual
  model.meta.atcDirection = 'left'
  assert text() == left
  model.meta.atcDirection = 'right'
  assert text() == manual
  model.meta.navCommand = 10
  assert text() == right
  model.meta.navCommand = 20
  assert text() == manual
  model.meta.navCommand = 10
  model.meta.navMapValid = False
  assert text() == manual
  model.meta.navMapValid = True
  sm.valid['modelV2'] = False
  assert text() == manual
  sm.valid['modelV2'], sm.alive['modelV2'] = True, False
  assert text() == manual
