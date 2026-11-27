#!/bin/sh
# SPDX-License-Identifier: MIT. Copyright (c) 2026 Blackshield; adapted from cursor/plugins pstack (MIT).
# Run TLC on one spec with a pinned, checksum-verified tla2tools.jar.
# Usage: run-tlc.sh <Spec.tla> [<Spec.cfg>]   (cfg defaults to the spec's name with .cfg)
# Exit: 0 no error found; 12 TLC safety violation; 64 usage; 65 jar checksum mismatch;
#       69 NOT RUN (java 11+, a hashing tool, a writable cache, a temp dir or the jar unavailable);
#       anything else is TLC's own.
set -eu
VERSION=1.7.4
SHA256=936a262061c914694dfd669a543be24573c45d5aa0ff20a8b96b23d01e050e88
URL="https://github.com/tlaplus/tlaplus/releases/download/v$VERSION/tla2tools.jar"

usage() {
  echo "usage: run-tlc.sh <Spec.tla> [<Spec.cfg>]  (the cfg must sit in the spec's directory)" >&2
  exit 64
}
dir_of() {
  case $1 in
    */*) d=${1%/*}; [ -n "$d" ] || d=/ ;;
    *) d=. ;;
  esac
  (CDPATH= cd -- "$d" && pwd -P)
}

# 1. Usage.
[ $# -ge 1 ] && [ $# -le 2 ] || usage
spec=$1
if [ $# -eq 2 ]; then cfg=$2; else cfg=${spec%.tla}.cfg; fi
[ -f "$spec" ] && [ -f "$cfg" ] || usage
spec_dir=$(dir_of "$spec") || usage
cfg_dir=$(dir_of "$cfg") || usage
[ "$spec_dir" = "$cfg_dir" ] || usage

# 2. Java 11+.
command -v java >/dev/null 2>&1 || { echo "NOT RUN: java not found (TLC needs Java 11+)" >&2; exit 69; }
out=$(java -version 2>&1 | grep -v -e '^Picked up ' -e '^NOTE: Picked up ') || out=""
q=""
case $out in
  *\"*) q=${out#*\"}; q=${q%%\"*} ;;
esac
major=${q%%.*}
if [ "$major" = 1 ]; then q=${q#1.}; major=${q%%.*}; fi
major=${major%%[!0-9]*}
if [ -z "$major" ] || [ "$major" -lt 11 ]; then
  echo "NOT RUN: java 11+ not available" >&2
  exit 69
fi

# 3. Hashing.
if command -v sha256sum >/dev/null 2>&1; then hashcmd="sha256sum"
elif command -v shasum >/dev/null 2>&1; then hashcmd="shasum -a 256"
else echo "NOT RUN: no sha256sum or shasum" >&2; exit 69; fi
hash_of() {
  h=$($hashcmd < "$1") || return 1
  echo "${h%% *}"
}

# 4. Jar path.
own=1
if [ -n "${TLA2TOOLS_JAR:-}" ]; then jar=$TLA2TOOLS_JAR; own=0
elif [ -n "${XDG_CACHE_HOME:-}" ]; then jar=$XDG_CACHE_HOME/tla2tools/tla2tools-$VERSION.jar
elif [ -n "${HOME:-}" ]; then jar=$HOME/.cache/tla2tools/tla2tools-$VERSION.jar
else echo "NOT RUN: no jar location" >&2; exit 69; fi
case $jar in
  /*) ;;
  *) jar=$PWD/$jar ;;
esac

# 5. Download.
if [ ! -f "$jar" ]; then
  mkdir -p "${jar%/*}" 2>/dev/null || { echo "NOT RUN: jar cache not writable" >&2; exit 69; }
  tmpjar=$(mktemp "$jar.XXXXXX" 2>/dev/null) || { echo "NOT RUN: jar cache not writable" >&2; exit 69; }
  if ! command -v curl >/dev/null 2>&1 || ! curl -fsSL -o "$tmpjar" "$URL"; then
    rm -f "$tmpjar"
    echo "NOT RUN: could not download tla2tools $VERSION" >&2
    exit 69
  fi
  got=$(hash_of "$tmpjar") || got=""
  if [ "$got" != "$SHA256" ]; then
    rm -f "$tmpjar"
    echo "checksum mismatch for downloaded $URL" >&2
    exit 65
  fi
  mv "$tmpjar" "$jar"
fi

# 6. Copy, then checksum the copy: TLC runs the bytes that were hashed.
meta=$(mktemp -d) || { echo "NOT RUN: no writable temp directory" >&2; exit 69; }
trap 'rm -rf "$meta"' EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
cp "$jar" "$meta/tla2tools.jar" 2>/dev/null || { echo "NOT RUN: could not copy $jar" >&2; exit 69; }
got=$(hash_of "$meta/tla2tools.jar") || got=""
if [ "$got" != "$SHA256" ]; then
  if [ "$own" = 1 ]; then
    rm -f "$jar"
    echo "removed $jar; the next run downloads it again" >&2
  fi
  echo "checksum mismatch for $jar" >&2
  exit 65
fi

# 7. Run.
cd "$spec_dir"
rc=0; java -XX:+UseParallelGC -cp "$meta/tla2tools.jar" tlc2.TLC -workers 1 -metadir "$meta" -config "${cfg##*/}" "${spec##*/}" || rc=$?; exit $rc
