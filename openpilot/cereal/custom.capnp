using Cxx = import "/include/c++.capnp";
$Cxx.namespace("cereal");

@0xb526ba661d550a59;

# custom.capnp: a home for empty structs reserved for custom forks
# These structs are guaranteed to remain reserved and empty in mainline
# cereal, so use these if you want custom events in your fork.

# DO rename the structs
# DON'T change the identifier (e.g. @0x81c2f05a394cf4af)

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
  camRearHoldDist @14 :Float32;
  camDistanceAge @15 :Float32;
  camDistanceId @16 :Int64;
  camLimitSpeedLeftDistPrecise @17 :Float32;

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
  arrivalTime @10 :Int64;  # Unix seconds, zero when the navigation app has no estimate.
  naviType @11 :Int32 = -1;  # Source of the guidance, -1 if absent.
  # The two points can have identical turn codes but different instruction text.
  unprotectedLeft @12 :Bool;
  nextUnprotectedLeft @13 :Bool;
  remainingSeconds @14 :Int32 = -1;  # Original route estimate, before local ETA conversion.
  # Naver guide inferred from an explicit instruction. Zero means no extra detail.
  naverGuideHint @15 :UInt16;
  nextNaverGuideHint @16 :UInt16;
  # Receipt metadata for observers. Legacy messages have all four values zero.
  sessionId @17 :UInt64;  # Nonzero per relay connection.
  routeEpoch @18 :UInt32;  # Changes on navigation boundaries, including invalidation.
  guidanceSeq @19 :UInt32;  # Valid active guidance frames received in this session.
  guidanceMonoTime @20 :UInt64;  # Receiver monotonic ns. Zero until fresh guidance in this epoch.
  clusterServiceAreaDistance @21 :Int32 = -1;  # Deprecated. Reserved for reading older route estimates.
  # Display only. Offline evidence for a Naver 118 without an explicit guide.
  naverUnderpass @22 :Bool;
  nextNaverUnderpass @23 :Bool;
}

struct NaviTbtRoute @0xf35cc4560bbf6ec2 {
  # Use only with a fresh NaviTbt from the same session and route epoch.
  sessionId @0 :UInt64;
  routeEpoch @1 :UInt32;
  points @2 :Data;  # Up to 65536 big-endian (latitude, longitude) Float32 pairs. Empty clears the route.
}

struct AtcSensors @0xda96579883444c35 {
  laneValid @0 :Bool;
  rearValid @1 :Bool;
  signalsValid @2 :Bool;
  leftBlocked @3 :Bool;
  rightBlocked @4 :Bool;
  signalActive @5 :Bool;
  laneMonoTime @6 :UInt64;  # Receipt of the selected camera lane frame, zero if invalid
  cancelButtonCount @7 :UInt8;  # Driver cancel presses between model frames, wraps at 256
  signalBlock @8 :SignalBlock;  # Lateral requests only. Existing recordings default to none.
  signalSync @9 :Bool;  # Panda stock-synchronized SPAS transport selected

  enum SignalBlock {
    none @0;
    restoring @1;
    timeout @2;
    rejected @3;
    failed @4;
  }
}

struct NavVehiclePosition @0x80ae746ee2596b11 {
  # Read-only OEM position for route rendering. Never publish this as a GNSS fix.
  latitude @0 :Float64;
  longitude @1 :Float64;
  speed @2 :Float32;  # m/s from carState at CAN receipt
  status @3 :Status;

  enum Status {
    checking @0;
    ready @1;
    invalid @2;
    discontinuity @3;
    frozen @4;
    jump @5;
    canError @6;
  }
}

struct CustomReserved5 @0xa5cd762cd951a455 {
}

struct CustomReserved6 @0xf98d843bfd7004a3 {
}

struct CustomReserved7 @0xb86e6369214c01c8 {
}

struct CustomReserved8 @0xf416ec09499d9d19 {
}

struct CustomReserved9 @0xa1680744031fdb2d {
}

struct CustomReserved10 @0xcb9fd56c7057593a {
}

struct CustomReserved11 @0xc2243c65e0340384 {
}

struct CustomReserved12 @0x9ccdc8676701b412 {
}

struct CustomReserved13 @0xcd96dafb67a082d0 {
}

struct CustomReserved14 @0xb057204d7deadf3f {
}

struct CustomReserved15 @0xbd443b539493bc68 {
}

struct CustomReserved16 @0xfc6241ed8877b611 {
}

struct CustomReserved17 @0xa30662f84033036c {
}

struct CustomReserved18 @0xc86a3d38d13eb3ef {
}

struct CustomReserved19 @0xa4f1eb3323f5f582 {
}
