#!/bin/bash
# Package native UI separately from the local ML runtime and models.
set -euo pipefail
cd "$(dirname "$0")"
BOOKING_ROOT="${BOOKING_ROOT:-$(cd ../../.. && pwd)/booking-assistant}"
test -f "$BOOKING_ROOT/assistant/daemon.py" || { echo "请设置 BOOKING_ROOT 指向 booking-assistant"; exit 1; }
app="$PWD/.build/MilkBirdVoice.app"
bundle="$app/Contents"
mkdir -p "$bundle/MacOS" "$bundle/Resources"
cargo rustc --locked --release --manifest-path ../pet/Cargo.toml --features voice-host --lib --crate-type staticlib
swiftc -O -import-objc-header Pet.h -o "$bundle/MacOS/MilkBirdVoice" *.swift \
  ../pet/target/release/libmilkbird_pet.a -framework AppKit -framework QuartzCore -framework CoreGraphics -framework CoreFoundation
cp Info.plist "$bundle/"
printf '%s' "$(cd "$BOOKING_ROOT" && pwd)" > "$bundle/Resources/booking-path"
codesign --force --sign - "$app"
