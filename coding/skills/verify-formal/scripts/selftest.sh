#!/usr/bin/env bash
# Test run-tlc.sh against real TLC: every exit, the download and the checksum paths.
# Needs Java 11+ and network for the first jar download. Exit 77: NOT RUN (no download possible).
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
runner="$here/run-tlc.sh"
fix="$here/fixtures"

tmp=$(mktemp -d "${TMPDIR:-/tmp}/verify-formal selftest.XXXXXX")
trap 'chmod -R u+w "$tmp" 2>/dev/null || true; rm -rf "$tmp"' EXIT
fail() { echo "selftest: FAIL: $*" >&2; exit 1; }
rc=0
run() { rc=0; "$@" >"$tmp/out" 2>"$tmp/err" || rc=$?; }
want_rc() { [ "$rc" -eq "$1" ] || fail "$2: exit $rc, want $1 ($(head -c 300 "$tmp/err"))"; }
want_err() { grep -q "$1" "$tmp/err" || fail "$2: stderr lacks '$1' ($(head -c 300 "$tmp/err"))"; }

# 1. Syntax.
sh -n "$runner" || fail "sh -n run-tlc.sh"

jar="$tmp/fresh/tla2tools.jar"

# 2. Usage.
run env TLA2TOOLS_JAR="$jar" "$runner"
want_rc 64 "no arguments"
cp "$fix/Pass.cfg" "$tmp/Pass.cfg"
run env TLA2TOOLS_JAR="$jar" "$runner" "$fix/Toy.tla" "$tmp/Pass.cfg"
want_rc 64 "cfg in another directory"

# 3. No java on PATH.
run env PATH=/nonexistent TLA2TOOLS_JAR="$jar" /bin/sh "$runner" "$fix/Toy.tla" "$fix/Pass.cfg"
want_rc 69 "no java"
want_err "java not found" "no java"

# 4. The macOS stub: java exists and fails.
mkdir "$tmp/stub"
printf '#!/bin/sh\nexit 1\n' > "$tmp/stub/java"
chmod +x "$tmp/stub/java"
run env PATH="$tmp/stub:$PATH" TLA2TOOLS_JAR="$jar" "$runner" "$fix/Toy.tla" "$fix/Pass.cfg"
want_rc 69 "java stub"
want_err "java 11+ not available" "java stub"

# 5. Java 8.
mkdir "$tmp/old"
printf '#!/bin/sh\necho "java version \\"1.8.0_392\\"" >&2\nexit 0\n' > "$tmp/old/java"
chmod +x "$tmp/old/java"
run env PATH="$tmp/old:$PATH" TLA2TOOLS_JAR="$jar" "$runner" "$fix/Toy.tla" "$fix/Pass.cfg"
want_rc 69 "java 8"
want_err "java 11+ not available" "java 8"

# 6. A fresh download, then a passing run.
run env TLA2TOOLS_JAR="$jar" "$runner" "$fix/Toy.tla" "$fix/Pass.cfg"
if [ "$rc" -eq 69 ]; then
  echo "selftest: NOT RUN: $(head -c 300 "$tmp/err")"
  exit 77
fi
want_rc 0 "fresh download and pass"
if command -v sha256sum >/dev/null 2>&1; then sum=$(sha256sum < "$jar"); else sum=$(shasum -a 256 < "$jar"); fi
echo "jar sha256: ${sum%% *}"

# 7. From inside the fixtures directory, with ./ and absolute paths.
( cd "$fix" && rc=0 && TLA2TOOLS_JAR="$jar" "$runner" ./Toy.tla "$PWD/Pass.cfg" >/dev/null 2>&1 || exit 1 ) \
  || fail "relative spec with absolute cfg"

# 8. A violated invariant.
run env TLA2TOOLS_JAR="$jar" "$runner" "$fix/Toy.tla" "$fix/Fail.cfg"
want_rc 12 "invariant violation"
grep -q "Invariant Small is violated" "$tmp/out" || fail "violation line missing"
echo "fail rc=$rc: $(grep 'Invariant Small is violated' "$tmp/out" | head -1)"

# 9. Checksum mismatches.
printf 'x' > "$tmp/bogus.jar"
run env TLA2TOOLS_JAR="$tmp/bogus.jar" "$runner" "$fix/Toy.tla" "$fix/Pass.cfg"
want_rc 65 "bad user jar"
[ -f "$tmp/bogus.jar" ] || fail "a user-set jar was removed"
mkdir -p "$tmp/xdg/tla2tools"
printf 'x' > "$tmp/xdg/tla2tools/tla2tools-1.7.4.jar"
run env -u TLA2TOOLS_JAR XDG_CACHE_HOME="$tmp/xdg" "$runner" "$fix/Toy.tla" "$fix/Pass.cfg"
want_rc 65 "bad cache jar"
[ ! -e "$tmp/xdg/tla2tools/tla2tools-1.7.4.jar" ] || fail "the bad cache jar was kept"
want_err "removed" "bad cache jar"
mkdir "$tmp/badcurl"
cat > "$tmp/badcurl/curl" <<'EOF'
#!/bin/sh
out=""
while [ $# -gt 0 ]; do
  if [ "$1" = "-o" ]; then out=$2; fi
  shift
done
printf 'x' > "$out"
exit 0
EOF
chmod +x "$tmp/badcurl/curl"
run env PATH="$tmp/badcurl:$PATH" TLA2TOOLS_JAR="$tmp/dl/tla2tools.jar" "$runner" "$fix/Toy.tla" "$fix/Pass.cfg"
want_rc 65 "bad download"
[ -z "$(ls -A "$tmp/dl")" ] || fail "a bad download left a file"

# 10. A cache that cannot be written (root ignores the mode, so skip there).
if [ "$(id -u)" != 0 ]; then
  mkdir "$tmp/ro" && chmod 555 "$tmp/ro"
  run env TLA2TOOLS_JAR="$tmp/ro/sub/x.jar" "$runner" "$fix/Toy.tla" "$fix/Pass.cfg"
  want_rc 69 "unwritable cache"
  want_err "jar cache not writable" "unwritable cache"
  mkdir "$tmp/ro2" && chmod 555 "$tmp/ro2"
  run env TLA2TOOLS_JAR="$tmp/ro2/x.jar" "$runner" "$fix/Toy.tla" "$fix/Pass.cfg"
  want_rc 69 "read-only cache directory"
  want_err "jar cache not writable" "read-only cache directory"
else
  echo "selftest: skipped case 10 (running as root)"
fi

# 11. TLC leaves nothing behind.
[ -z "$(find "$fix" -name states)" ] || fail "a states directory was left in the fixtures"
[ "$(ls "$fix" | wc -l | tr -d ' ')" = 3 ] || fail "the fixtures directory changed"

echo "selftest: OK"
