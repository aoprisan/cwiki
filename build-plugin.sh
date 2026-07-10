#!/bin/sh
# Assemble the Claude Code plugin from source: repowiki-plugin/ + the canonical
# repowiki.py, staged into dist/repowiki-plugin/ and zipped.
#
# repowiki.py is not committed inside repowiki-plugin/ — it would be a second
# copy of the same file, free to drift. It is vendored here at build time.
set -eu

cd "$(dirname "$0")"
out=dist

rm -rf "$out"
mkdir -p "$out/repowiki-plugin/skills/wiki/scripts"

cp -R repowiki-plugin/. "$out/repowiki-plugin/"
cp repowiki.py "$out/repowiki-plugin/skills/wiki/scripts/repowiki.py"
chmod +x "$out/repowiki-plugin/skills/wiki/scripts/repowiki.py"

(cd "$out" && zip -qrX repowiki-plugin.zip repowiki-plugin)

echo "built $out/repowiki-plugin.zip"
echo "try it: claude --plugin-dir $(pwd)/$out/repowiki-plugin"
