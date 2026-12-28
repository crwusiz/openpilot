"""N16 startup messages shared by the device and the web dashboard."""

LABELS = {
  "connecting": ("Waiting for Chestnut", "Chestnut 연결 대기"),
  "checking": ("Checking saved model", "저장 모델 확인 중"),
  "restoring": ("Checking previous build", "이전 빌드 검증·복원 중"),
  "recovering": ("Checking pre-update build", "업데이트 전 모델 검증·복원 중"),
  "retrying": ("Retrying Chestnut connection", "Chestnut 연결 재시도 중"),
  "source": ("1/4 Checking ONNX", "1/4 ONNX 원본 검증"),
  "compiling": ("2/4 tinygrad build", "2/4 tinygrad 빌드"),
  "testing": ("3/4 JIT reload test", "3/4 추론 테스트"),
  "verifying": ("3/4 Checking output", "3/4 빌드 결과 검증"),
  "installing": ("4/4 Installing", "4/4 설치 중"),
  "loading": ("Loading model", "모델 로딩 중"),
  "prepared": ("Build ready", "빌드 확인 완료"),
  "ready": ("Loaded and ready", "모델 로드 완료"),
  "chestnut": ("Check Chestnut power", "Chestnut 전원·연결 확인"),
  "stock_models": ("Check stock model files", "기본 모델·warp 파일 확인"),
  "source_invalid": ("Check ONNX and Git LFS", "ONNX 원본·Git LFS 확인"),
  "disabled": ("Navigation disabled", "내비게이션 꺼짐"),
  "space": ("Low free space", "저장 공간 부족"),
  "busy": ("Chestnut in use", "Chestnut 사용 중"),
  "timeout": ("Build timed out", "빌드 시간 초과"),
  "interrupted": ("Build interrupted", "빌드 중단"),
  "failed": ("Build failed", "빌드 실패"),
  "check_failed": ("Model check failed", "저장 모델 확인 실패"),
  "source_failed": ("ONNX read failed", "ONNX 읽기 실패"),
  "compile_failed": ("tinygrad build failed", "tinygrad 빌드 실패"),
  "test_failed": ("JIT reload test failed", "추론 테스트 실패"),
  "verify_failed": ("Output validation failed", "빌드 결과 검증 실패"),
  "install_failed": ("Model install failed", "모델 설치 실패"),
  "load_failed": ("Load failed", "모델 로드 실패"),
}

BUILD_ERRORS = {
  "checking": "check_failed", "restoring": "check_failed", "recovering": "check_failed",
  "source": "source_failed", "compiling": "compile_failed",
  "testing": "test_failed", "verifying": "verify_failed", "installing": "install_failed",
}
REJECTED_BUILD = frozenset(("source_invalid", "space", "failed", "timeout", "interrupted", *BUILD_ERRORS.values()))


def preparation_label(value: str, korean: bool) -> str:
  state, _, elapsed = value.partition(":")
  label = LABELS.get(state, ("Reboot to prepare N16", "재부팅 시 준비"))[int(korean)]
  if elapsed.isdecimal() and len(elapsed) <= 4:
    return f"{label} · {elapsed}{'초' if korean else 's'}"
  return label
