#!/usr/bin/env bash
# Pin file: print the one ShellCheck this repository tests, as
# `shellcheck@X.Y.Z`.
#
# This file is the pin. CI installs that GitHub release instead of whatever
# `brew install shellcheck` or `apt-get install shellcheck` resolves that day.
# ShellCheck 0.12.0 (2026-12-02) added SC2337; unpinned Homebrew CI followed
# it on 2026-12-11 and failed a tree that still passed local 0.11.0.
set -euo pipefail

printf 'shellcheck@%s\n' "0.11.0"
