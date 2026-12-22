#!/usr/bin/env bash
# Build an unsigned IPA from the checkout in the current directory.
# Usage: [VERSION_SUFFIX=nightly.20260101] build.sh OUTPUT.ipa CUSTOM_SCRIPT
# OUTPUT.ipa must be an absolute path.
# CUSTOM_SCRIPT (builds/<owner>.<repo>.sh) replaces the detection below when it
# exists. It runs in the checkout and must write the IPA to its first argument.
set -euo pipefail

output=$1
custom=$2

shallowest() { # print the match closest to the repository root
  find . -name "$1" -not -path '*/.build/*' -not -path '*/Pods/*' -not -path '*.xcodeproj/*' |
    awk -F/ '{ print NF "\t" $0 }' | sort -n | head -n 1 | cut -f 2-
}

build_project() {
  spec=$(shallowest project.yml)
  if [[ -n $spec ]]; then
    brew install --quiet xcodegen
    (cd "$(dirname "$spec")" && xcodegen generate)
  fi

  podfile=$(shallowest Podfile)
  if [[ -n $podfile ]]; then
    (cd "$(dirname "$podfile")" && pod install)
  fi

  container=$(shallowest '*.xcworkspace')
  kind=-workspace
  if [[ -z $container ]]; then
    container=$(shallowest '*.xcodeproj')
    kind=-project
  fi
  if [[ -z $container ]]; then
    echo "::error::No Xcode project found. Add a custom build script."
    exit 1
  fi

  # Prefer the scheme named after the project, then the first that is not a test or another platform.
  scheme=$(xcodebuild -list -json "$kind" "$container" | python3 -c '
import json, re, sys
text = sys.stdin.read()
listing = json.loads(text[text.index("{"):])
schemes = next(iter(listing.values()))["schemes"]
name = sys.argv[1]
usable = [s for s in schemes if not re.search("test|widget|extension|macos|tvos|watch", s, re.I)]
print(name if name in schemes else (usable or schemes)[0])
' "$(basename "$container" | sed 's/\.[^.]*$//')")
  echo "Building scheme $scheme of $container"

  derived=$(mktemp -d)
  xcodebuild build "$kind" "$container" -scheme "$scheme" \
    -configuration Release -sdk iphoneos -destination 'generic/platform=iOS' \
    -derivedDataPath "$derived" -skipMacroValidation -skipPackagePluginValidation \
    CODE_SIGNING_ALLOWED=NO -quiet

  app=$(find "$derived/Build/Products/Release-iphoneos" -maxdepth 1 -name '*.app' | head -n 1)
  if [[ -z $app ]]; then
    echo "::error::The build produced no app."
    exit 1
  fi
  stage=$(mktemp -d)
  mkdir "$stage/Payload"
  ditto "$app" "$stage/Payload/$(basename "$app")"
  (cd "$stage" && zip -qry app.ipa Payload)
  mv "$stage/app.ipa" "$output"
}

# Append the suffix to the version of the app and its extensions. The IPA is unsigned, so nothing breaks.
add_version_suffix() {
  local stage
  stage=$(mktemp -d)
  unzip -q "$output" -d "$stage"
  python3 - "$stage" "$VERSION_SUFFIX" <<'PY'
import plistlib
import sys
from pathlib import Path

root, suffix = Path(sys.argv[1]), sys.argv[2]
for pattern in ("*.app", "*.app/PlugIns/*.appex", "*.app/Extensions/*.appex"):
    for path in root.glob(f"Payload/{pattern}/Info.plist"):
        info = plistlib.loads(path.read_bytes())
        if "CFBundleShortVersionString" in info:
            info["CFBundleShortVersionString"] += f"-{suffix}"
            path.write_bytes(plistlib.dumps(info, fmt=plistlib.FMT_BINARY))
PY
  rm "$output"
  (cd "$stage" && zip -qry "$output" .)
}

if [[ -f $custom ]]; then
  bash "$custom" "$output"
else
  build_project
fi
if [[ -n ${VERSION_SUFFIX:-} ]]; then
  add_version_suffix
fi
