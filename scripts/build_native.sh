#!/bin/zsh
set -e
cd "$(dirname "$0")/.."

build() {
  swiftc -O -emit-library -o spoke/native/libSpokeUI.dylib -module-name SpokeUI -parse-as-library -swift-version 5 \
    -target arm64-apple-macos13.0 "$@" spoke/native/*.swift
}

log=$(mktemp)
trap 'rm -f "$log"' EXIT
if build 2>"$log"; then
  exit 0
fi
if ! grep -q "SwiftUIMacros" "$log"; then
  cat "$log" >&2
  exit 1
fi
for sdk in $(ls -d "$(xcode-select -p)"/SDKs/MacOSX[0-9]*.sdk 2>/dev/null | sort -rV); do
  if build -sdk "$sdk" 2>/dev/null; then
    echo "SDK по умолчанию без SwiftUIMacros, собрано с $(basename "$sdk")" >&2
    exit 0
  fi
done
cat "$log" >&2
exit 1
