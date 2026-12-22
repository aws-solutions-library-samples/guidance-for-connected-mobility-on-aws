#!/bin/sh
# Pins for FWE's SOME/IP build dependencies, checked right before install-deps-native.sh clones them.
#
# Spec: .kiro/specs/2026-12-02-fwe-edge-interfaces/ (D7). Sources and dates: docs/tech.md
# § "FWE edge interfaces" (all releases are from 2022-2024, so the 7-day quarantine is met).
#
# install-deps-native.sh clones each dependency by tag (`git clone -b <tag>`) and deletes the
# source afterwards, so the commit can't be checked on the clone itself. This script checks, in
# the FWE source tree it runs in:
#   1. install-deps-versions.sh still names exactly these versions;
#   2. `git ls-remote <repo> <tag>` returns exactly the expected tag line(s). Exactly: `git clone -b`
#      would prefer a branch with the same name over the tag.
# The two CommonAPI generator zips are checked by SHA-256 inside install-deps-native.sh itself
# (Dockerfile.fwe inserts a sha256sum line after each wget), because they are downloaded there.
#
# Run from the FWE source root. Exit 0 when every pin holds, 1 otherwise.
set -eu

fail() {
    echo "ERROR: $*" >&2
    exit 1
}

version() {
    n="$(grep -c "^export $1=\"$2\"\$" tools/install-deps-versions.sh || true)"
    test "$n" = "1" || fail "install-deps-versions.sh no longer pins $1=\"$2\" (found $n matching lines)"
}

tag() {
    got="$(git ls-remote "$1" "$2")"
    test "$got" = "$3" || fail "$1 $2 resolves to [$got], expected [$3]"
}

version VERSION_VSOMEIP 3.5.1
version VERSION_COMMON_API 3.2.4
version VERSION_COMMON_API_SOMEIP 3.2.4
version VERSION_COMMON_API_GENERATOR 3.2.15
version VERSION_PYBIND11 v2.10.0

TAB="$(printf '\t')"

tag https://github.com/COVESA/vsomeip.git 3.5.1 \
    "0b83e24d16e1611958194e9b727136522f46556b${TAB}refs/tags/3.5.1"
tag https://github.com/COVESA/capicxx-core-runtime.git 3.2.4 \
    "0e1d97ef0264622194a42f20be1d6b4489b310b5${TAB}refs/tags/3.2.4"
tag https://github.com/COVESA/capicxx-someip-runtime.git 3.2.4 \
    "86dfd69802e673d00aed0062f41eddea4670b571${TAB}refs/tags/3.2.4"
# pybind11's tag is annotated: the name resolves to the tag object, and `^{}` to the commit.
tag https://github.com/pybind/pybind11.git v2.10.0 \
    "8d298f32f3bf5c1854adeadf7f1ec1c236dd5221${TAB}refs/tags/v2.10.0"
tag https://github.com/pybind/pybind11.git 'refs/tags/v2.10.0^{}' \
    "aa304c9c7d725ffb9d10af08a3b34cb372307020${TAB}refs/tags/v2.10.0^{}"

echo "SOME/IP dependency pins OK"
