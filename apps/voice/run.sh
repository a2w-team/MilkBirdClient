#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"
ROOT="$PWD"
BOOKING_ROOT="${BOOKING_ROOT:-$(cd ../../.. && pwd)/booking-assistant}"
test -f "$BOOKING_ROOT/assistant/daemon.py" || { echo "请设置 BOOKING_ROOT 指向 booking-assistant"; exit 1; }
app="$ROOT/.build/MilkBirdVoice.app"
bundle="$app/Contents"
mkdir -p "$bundle/MacOS" "$bundle/Resources" .build/samples
if ! test -f .build/env/.ready; then
  python3 -m venv .build/env
  .build/env/bin/python -m pip install 'sherpa-onnx==2.0.4' 'numpy>=1.26,<3' 'requests>=2.32,<3'
  touch .build/env/.ready
fi
if ! test -s .build/model/tokens.txt; then
  archive=sherpa-onnx-x-asr-160ms-streaming-zipformer-transducer-zh-en-int8-2026-06-05.tar.bz2
  curl -fL --retry 2 "https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/$archive" -o .build/asr.tar.bz2
  echo 'bdf2c0f2474d34bf479871b0f298c74a6f6bf15f24a492dc5401aa3041811915  .build/asr.tar.bz2' | shasum -a 256 -c -
  mkdir -p .build/model
  tar -xjf .build/asr.tar.bz2 --strip-components 1 -C .build/model
fi
i=0
for phrase in '帮我订个会议室' '明天下午三点，六个人' '一个小时，项目周会' '等一下，改成四点'; do
  wav=".build/samples/$i.wav"
  if ! test -s "$wav"; then say -v Tingting -r 185 -o "$wav" --data-format=LEI16@16000 "$phrase"; fi
  i=$((i+1))
done
cargo run --quiet --locked --release --manifest-path ../pet/Cargo.toml --bin voice_frames -- "$bundle/Resources/frames"
cp Info.plist "$bundle/"
printf '%s' "$BOOKING_ROOT" > "$bundle/Resources/booking-path"
swiftc -O -o "$bundle/MacOS/MilkBirdVoice" *.swift
codesign --force --sign - "$app"
if [[ "${1:-}" != "--build" ]]; then open "$app" --args "$@"; fi
