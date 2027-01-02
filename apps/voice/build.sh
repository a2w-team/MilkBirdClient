#!/bin/bash
# Package native UI separately from the local ML runtime and models.
set -euo pipefail
cd "$(dirname "$0")"
BOOKING_ROOT="${BOOKING_ROOT:-$(cd ../../.. && pwd)/booking-assistant}"
test -f "$BOOKING_ROOT/assistant/daemon.py" || { echo "请设置 BOOKING_ROOT 指向 booking-assistant"; exit 1; }
# Optionally use this Mac's existing SenseVoice CPU model for mic and typed-demo parity.
sense="${MILKBIRD_SENSE_ROOT:-$(cd ../../../../.. && pwd)/WristMemo/wristmemo}"
if [[ -f "$sense/Shared/CoreMLSenseVoice.swift" && -d "$sense/iPhoneApp/Models/SenseVoiceCoreML" ]]; then
  sed 's/static let textNorm: Int32 = 14/static let textNorm: Int32 = 15/' "$sense/Shared/CoreMLSenseVoice.swift" > .build/SenseRaw.swift
  grep -q 'static let textNorm: Int32 = 15' .build/SenseRaw.swift
  swiftc -O -emit-library .build/SenseRaw.swift "$sense/Shared/Localization.swift" sense/bridge.swift -o .build/sense.dylib
  printf '%s' "$sense/iPhoneApp/Models" > .build/sense-path
else
  rm -f .build/sense-path
fi
swiftc -parse-as-library login/sso.swift -o .build/CampusSSO
app="$PWD/.build/MilkBirdVoice.app"
bundle="$app/Contents"
mkdir -p "$bundle/MacOS" "$bundle/Resources"
cargo rustc --locked --release --manifest-path ../pet/Cargo.toml --features voice-host --lib --crate-type staticlib
swiftc -O -import-objc-header Pet.h -o "$bundle/MacOS/MilkBirdVoice" *.swift \
  ../pet/target/release/libmilkbird_pet.a -framework AppKit -framework QuartzCore -framework CoreGraphics -framework CoreFoundation
cp Info.plist "$bundle/"
printf '%s' "$(cd "$BOOKING_ROOT" && pwd)" > "$bundle/Resources/booking-path"
codesign --force --sign - "$app"
