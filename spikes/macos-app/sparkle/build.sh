#!/usr/bin/env bash
# The Sparkle spike's builder (#1462, the record: README.md):
# builds two ad-hoc-signed versions of the spike app, signs the
# v1.1 zip with the EdDSA key, and writes the appcast. Run from a
# directory holding the extracted Sparkle 2.10.1 release (the
# framework, bin/) and the compiled `spike-bin` from main.m.
#
#   clang -F . -framework Cocoa -framework Sparkle \
#       -rpath @loader_path/../Frameworks main.m -o spike-bin
#   ./bin/generate_keys            # the EdDSA pair (keychain)
#   ./bin/generate_keys -x spike-private.key
#
# The appcast serves over a plain http.server on 8123; the spike's
# SUFeedURL names it. Adapted from the run that produced the
# record's log: the paths are absolute to the run's directory.
set -euo pipefail
cd /tmp/sparkle-spike
for VER in 1.0 1.1; do
  APP=apps/msks-spike-$VER.app
  rm -rf "$APP"
  mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Frameworks"
  sed "s/__VERSION__/$VER/" Info.plist >"$APP/Contents/Info.plist"
  cp spike-bin "$APP/Contents/MacOS/spike"
  cp -R Sparkle.framework "$APP/Contents/Frameworks/Sparkle.framework"
  # ad-hoc, inside-out: the framework's nested bits first, then
  # the app itself — the same order a Developer ID re-sign takes
  codesign --force --sign - \
    "$APP/Contents/Frameworks/Sparkle.framework/Versions/B/XPCServices/Downloader.xpc"
  codesign --force --sign - \
    "$APP/Contents/Frameworks/Sparkle.framework/Versions/B/XPCServices/Installer.xpc"
  codesign --force --sign - \
    "$APP/Contents/Frameworks/Sparkle.framework/Versions/B/Updater.app"
  codesign --force --sign - "$APP/Contents/Frameworks/Sparkle.framework"
  codesign --force --sign - "$APP"
  codesign --verify --deep --strict "$APP" && echo "$VER signed + verified"
done
# the update: v1.1 zipped with its bundle parent, EdDSA-signed
rm -f serve/msks-spike-1.1.app.zip serve/appcast.xml
mkdir -p serve
ditto -c -k --keepParent apps/msks-spike-1.1.app serve/msks-spike-1.1.app.zip
SIG=$(./bin/sign_update serve/msks-spike-1.1.app.zip \
  --ed-key-file spike-private.key | sed 's/sparkle:edSignature="//;s/".*//')
LEN=$(stat -f%z serve/msks-spike-1.1.app.zip)
cat >serve/appcast.xml <<XML
<?xml version="1.0" encoding="utf-8"?>
<rss version="2.0" xmlns:sparkle="http://www.andymatuschak.org/xml-namespaces/sparkle">
  <channel>
    <title>msks spike</title>
    <item>
      <title>Version 1.1</title>
      <sparkle:version>1.1</sparkle:version>
      <sparkle:shortVersionString>1.1</sparkle:shortVersionString>
      <link>http://127.0.0.1:8123/appcast.xml</link>
      <enclosure url="http://127.0.0.1:8123/msks-spike-1.1.app.zip"
                 sparkle:edSignature="$SIG" length="$LEN"
                 type="application/octet-stream" />
    </item>
  </channel>
</rss>
XML
echo "appcast written (zip $LEN bytes)"
# then: (cd serve && python3 -m http.server 8123 &) and
#   open apps/msks-spike-1.0.app
# The round's log lands in launched.log.
