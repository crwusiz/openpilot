from pathlib import Path

import capnp
import pytest


# The original wire layouts before the rear-camera and guidance receipt fields.
LEGACY_SCHEMA = """
@0xb526ba661d550a59;
struct NaviData @0x81c2f05a394cf4af {
  active @0 :Int16;
  roadLimitSpeed @1 :Int16;
  isHighway @2 :Bool;
  camType @3 :Int16;
  camLimitSpeedLeftDist @4 :Int16;
  camLimitSpeed @5 :Int16;
  sectionLimitSpeed @6 :Int16;
  sectionLeftDist @7 :Int16;
  sectionAvgSpeed @8 :Int16;
  sectionLeftTimeDEPRECATED @9 :Int16;
  sectionAdjustSpeed @10 :Bool;
  camSpeedFactor @11 :Float32;
  currentRoadName @12 :Text;
  ts @13 :TrafficSignal;
  struct TrafficSignal {
    isGreenLightOn @0 :Bool;
    isLeftLightOn @1 :Bool;
    isRedLightOn @2 :Bool;
    greenLightRemainTime @3 :Int16;
    leftLightRemainTime @4 :Int16;
    redLightRemainTime @5 :Int16;
    distance @6 :Int16;
  }
}
struct NaviTbt @0xaedffd8f31e7b55d {
  connected @0 :Bool;
  active @1 :Bool;
  guidanceValid @2 :Bool;
  turnType @3 :Int32;
  distance @4 :Int32 = -1;
  routePoints @5 :UInt32;
  guidanceAge @6 :Float32 = -1;
  nextTurnType @7 :Int32;
  nextDistance @8 :Int32 = -1;
  destinationDistance @9 :Int32 = -1;
  arrivalTime @10 :Int64;
  naviType @11 :Int32 = -1;
  unprotectedLeft @12 :Bool;
  nextUnprotectedLeft @13 :Bool;
  remainingSeconds @14 :Int32 = -1;
  naverGuideHint @15 :UInt16;
  nextNaverGuideHint @16 :UInt16;
}
"""


@pytest.fixture(scope="module")
def schemas(tmp_path_factory):
  cereal = Path(__file__).resolve().parents[3] / "cereal"
  legacy_path = tmp_path_factory.mktemp("navi_schema") / "legacy_custom.capnp"
  legacy_path.write_text(LEGACY_SCHEMA, encoding="utf-8")
  new_parser = capnp.SchemaParser()
  old_parser = capnp.SchemaParser()
  new = new_parser.load(str(cereal / "custom.capnp"), imports=[str(cereal)])
  old = old_parser.load(str(legacy_path))
  yield new, old


def test_rear_metadata_roundtrips_and_legacy_reader_keeps_original_fields(schemas):
  new, old = (schema.NaviData for schema in schemas)
  message = new.new_message(
    active=1, roadLimitSpeed=70, camType=75, camLimitSpeed=70, camLimitSpeedLeftDist=-10,
    camRearHoldDist=87.5, camDistanceAge=0.25, camDistanceId=2**63 - 1, camLimitSpeedLeftDistPrecise=-10.5,
    currentRoadName="금벽로", ts={"isRedLightOn": True, "distance": 50},
  )
  encoded = message.to_bytes()
  with new.from_bytes(encoded) as reader:
    assert reader.camRearHoldDist == 87.5
    assert reader.camDistanceAge == 0.25
    assert reader.camDistanceId == 2**63 - 1
    assert reader.camLimitSpeedLeftDistPrecise == -10.5
  with old.from_bytes(encoded) as reader:
    assert (reader.active, reader.roadLimitSpeed, reader.camType, reader.camLimitSpeed) == (1, 70, 75, 70)
    assert reader.camLimitSpeedLeftDist == -10
    assert reader.currentRoadName == "금벽로"
    assert reader.ts.isRedLightOn
    assert reader.ts.distance == 50


def test_legacy_message_reads_with_zero_defaults_for_new_fields(schemas):
  new, old = (schema.NaviData for schema in schemas)
  message = old.new_message(active=1, camType=3, camLimitSpeed=70, camLimitSpeedLeftDist=100)
  with new.from_bytes(message.to_bytes()) as reader:
    assert (reader.camType, reader.camLimitSpeed, reader.camLimitSpeedLeftDist) == (3, 70, 100)
    assert reader.camRearHoldDist == 0
    assert reader.camDistanceAge == 0
    assert reader.camDistanceId == 0
    assert reader.camLimitSpeedLeftDistPrecise == 0


def test_tbt_receipt_metadata_is_compatible_with_legacy_messages(schemas):
  new, old = (schema.NaviTbt for schema in schemas)
  display = {"connected": True, "active": True, "guidanceValid": True, "turnType": 118, "distance": 91,
             "guidanceAge": 0.25, "naviType": 1, "naverGuideHint": 63, "nextNaverGuideHint": 64}
  receipt = {"sessionId": 2**64 - 1, "routeEpoch": 2**32 - 1, "guidanceSeq": 2**32 - 1, "guidanceMonoTime": 12_000_000_000}
  encoded = new.new_message(**display, **receipt, naverUnderpass=True, nextNaverUnderpass=True).to_bytes()
  with new.from_bytes(encoded) as reader:
    assert reader.naverUnderpass and reader.nextNaverUnderpass
    assert all(getattr(reader, key) == value for key, value in receipt.items())
  with old.from_bytes(encoded) as reader:
    assert all(getattr(reader, key) == value for key, value in display.items())
  with new.from_bytes(old.new_message(**display).to_bytes()) as reader:
    assert all(getattr(reader, key) == 0 for key in receipt)
    assert not reader.naverUnderpass and not reader.nextNaverUnderpass
