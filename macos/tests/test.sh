#!/bin/sh
# Compile and run the parser and app model tests (macOS only, needs swiftc).
set -eu
cd "$(dirname "$0")/.."
[ "$(uname)" = "Darwin" ] || { echo "macOS only"; exit 1; }
mkdir -p build
swiftc -O -swift-version 5 -target "$(uname -m)-apple-macos14" \
  YouChatBar/Sources/Models.swift \
  YouChatBar/Sources/UsageParsers.swift \
  YouChatBar/Sources/UsageProviders.swift \
  YouChatBar/Sources/HubClient.swift \
  YouChatBar/Sources/AppModel.swift \
  tests/main.swift \
  -o build/parser-tests
./build/parser-tests
