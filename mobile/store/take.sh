#!/usr/bin/env bash
# Takes the App Store pictures in the iOS simulator: store/take.sh <path to DocuElevate.app> <output folder>
#
# The app has to be built for the simulator with store/entry.js as its entry (.github/workflows/mobile-store.yml).
# Writes <output>/<language>/<order>-<device>.png, the layout fastlane expects.
set -euo pipefail

app="$1"
out="$2"
here="$(cd "$(dirname "$0")" && pwd)"
server="http://localhost:8099"
server_pid=""
trap '[ -n "$server_pid" ] && kill "$server_pid" 2>/dev/null || true' EXIT

# The newest system this Xcode brings, and one device of each size that Apple asks for.
runtime="$(xcrun simctl list runtimes ios -j | node -e '
  const all = JSON.parse(require("fs").readFileSync(0)).runtimes.filter((one) => one.isAvailable);
  console.log(all.at(-1).identifier);')"

device_type() { # <name as a pattern>: the newest device whose name matches
  xcrun simctl list devicetypes -j | node -e '
    const all = JSON.parse(require("fs").readFileSync(0)).devicetypes;
    console.log(all.filter((one) => new RegExp(process.argv[1]).test(one.name)).at(-1).identifier);' "$1"
}

shoot() { # <label> <device name as a pattern> <width> <height>
  local label="$1" width="$3" height="$4" type device
  type="$(device_type "$2")"
  device="$(xcrun simctl create "store-$label" "$type" "$runtime")"
  xcrun simctl bootstatus "$device" -b
  xcrun simctl status_bar "$device" override --time 9:41 --batteryState charged --batteryLevel 100 \
    --wifiBars 3 --cellularBars 4 --dataNetwork wifi
  xcrun simctl ui "$device" appearance light
  xcrun simctl install "$device" "$app"
  for language in de en; do
    local locale="de-DE" region="de_DE"
    if [ "$language" = en ]; then locale="en-US" region="en_US"; fi
    mkdir -p "$out/$locale"
    STORE_LANG="$language" node "$here/server.mjs" &
    server_pid=$!
    sleep 1
    xcrun simctl launch --terminate-running-process "$device" org.docuelevate.mobile \
      -AppleLanguages "($language)" -AppleLocale "$region"
    node --input-type=module -e "
      const { SCENES } = await import('$here/demo-data.mjs');
      for (const [name, place] of SCENES) console.log(name + '\t' + place);" |
      while IFS=$'\t' read -r name place; do
        encoded="$(node -p 'encodeURIComponent(process.argv[1])' "$place")"
        curl -fsS -X POST "$server/scene?to=$encoded" >/dev/null
        for _ in $(seq 60); do
          curl -fsS "$server/scene" | grep -qF "\"shown\":\"$place\"" && break
          sleep 1
        done
        curl -fsS "$server/scene" | grep -qF "\"shown\":\"$place\"" || { echo "the app never reached $place" >&2; exit 1; }
        sleep 4 # pictures of the letters and the slide to the next screen
        file="$out/$locale/$name-$label.png"
        xcrun simctl io "$device" screenshot "$file" </dev/null
        size="$(sips -g pixelWidth -g pixelHeight "$file" | awk '/pixel/ {print $2}' | paste -sd x -)"
        [ "$size" = "${width}x${height}" ] || { echo "$file is $size, Apple wants ${width}x${height}" >&2; exit 1; }
      done
    kill "$server_pid"
    wait "$server_pid" 2>/dev/null || true
    server_pid=""
  done
  xcrun simctl delete "$device"
}

shoot iphone "^iPhone 17 Pro Max$" 1320 2868
shoot ipad "^iPad Pro 13-inch" 2064 2752
