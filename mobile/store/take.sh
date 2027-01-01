#!/usr/bin/env bash
# Takes the App Store pictures in the iOS simulator: store/take.sh <path to DocuElevate.app> <output folder>
#
# The app has to be built for the simulator with store/entry.js as its entry (.github/workflows/mobile-store.yml).
# Writes <output>/<language>/<order>-<device>.jpg, the layout fastlane expects.
set -euo pipefail

app="$1"
out="$2"
here="$(cd "$(dirname "$0")" && pwd)"
server="http://localhost:8099"
server_pid=""
trap '[ -n "$server_pid" ] && kill "$server_pid" 2>/dev/null || true' EXIT

# Prints "<system> <device type>": the newest iOS that has a device with this name, and its newest such device.
simulator() { # <device name as a pattern>
  xcrun simctl list runtimes ios -j | node -e '
    const number = (one) => one.version.split(".").reduce((sum, part) => sum * 1000 + Number(part), 0) *
      1000 ** (3 - one.version.split(".").length);
    const systems = JSON.parse(require("fs").readFileSync(0)).runtimes
      .filter((one) => one.isAvailable).sort((a, b) => number(b) - number(a));
    for (const system of systems) {
      const device = system.supportedDeviceTypes.filter((one) => new RegExp(process.argv[1]).test(one.name)).at(-1);
      if (device) {
        console.error(`${device.name}, ${system.name}`);
        console.log(system.identifier, device.identifier);
        process.exit();
      }
    }
    console.error("no simulator matches", process.argv[1]);
    process.exit(1);' "$1"
}

shoot() { # <label> <device name as a pattern> <width> <height>
  local label="$1" width="$3" height="$4" found device
  found="$(simulator "$2")"
  device="$(xcrun simctl create "store-$label" "${found#* }" "${found% *}")"
  xcrun simctl bootstatus "$device" -b >/dev/null
  xcrun simctl install "$device" "$app"
  for language in de en; do
    local locale="de-DE" region="de_DE"
    if [ "$language" = en ]; then locale="en-US" region="en_US"; fi
    mkdir -p "$out/$locale"
    # The date in the status bar of the iPad follows the language of the system, which is read at its start.
    xcrun simctl spawn "$device" defaults write -g AppleLanguages -array "$locale"
    xcrun simctl spawn "$device" defaults write -g AppleLocale "$region"
    xcrun simctl shutdown "$device"
    xcrun simctl bootstatus "$device" -b >/dev/null
    xcrun simctl status_bar "$device" override --time 9:41 --batteryState charged --batteryLevel 100 \
      --wifiBars 3 --cellularBars 4 --dataNetwork wifi
    xcrun simctl ui "$device" appearance light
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
        file="$out/$locale/$name-$label.jpg"
        xcrun simctl io "$device" screenshot "$file.png" </dev/null
        sips -s format jpeg -s formatOptions 95 "$file.png" --out "$file" >/dev/null # Apple refuses transparency
        rm "$file.png"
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
