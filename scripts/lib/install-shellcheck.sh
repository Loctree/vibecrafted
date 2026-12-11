#!/usr/bin/env bash
# install-shellcheck.sh — install the one ShellCheck this repository tests.
#
# Pair of scripts/lib/shellcheck-spec.sh. Checksums are fail-closed: bumping
# the spec without adding the matching official GitHub-release digest refuses
# to install. Default prefix is ~/.local/bin; override with
# SHELLCHECK_INSTALL_DIR. When GITHUB_PATH is set, the prefix is prepended
# for later workflow steps.
set -euo pipefail

here="$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)"
spec="$("$here/shellcheck-spec.sh")"
case "$spec" in
  shellcheck@[0-9]*.[0-9]*.[0-9]*)
    version="${spec#shellcheck@}"
    ;;
  *)
    printf 'install-shellcheck: %s is not shellcheck@X.Y.Z\n' "$spec" >&2
    exit 1
    ;;
esac

if ! command -v curl >/dev/null 2>&1; then
  printf 'install-shellcheck: curl is required\n' >&2
  exit 1
fi

os="$(uname -s)"
machine="$(uname -m)"
asset=""
case "${os}:${machine}" in
  Darwin:arm64 | Darwin:aarch64)
    asset="shellcheck-v${version}.darwin.aarch64.tar.xz"
    ;;
  Darwin:x86_64)
    asset="shellcheck-v${version}.darwin.x86_64.tar.xz"
    ;;
  Linux:x86_64 | Linux:amd64)
    asset="shellcheck-v${version}.linux.x86_64.tar.xz"
    ;;
  Linux:aarch64 | Linux:arm64)
    asset="shellcheck-v${version}.linux.aarch64.tar.xz"
    ;;
  *)
    printf 'install-shellcheck: unsupported platform %s/%s\n' "$os" "$machine" >&2
    exit 1
    ;;
esac

expected=""
case "$asset" in
  shellcheck-v0.11.0.darwin.aarch64.tar.xz)
    expected="56affdd8de5527894dca6dc3d7e0a99a873b0f004d7aabc30ae407d3f48b0a79"
    ;;
  shellcheck-v0.11.0.darwin.x86_64.tar.xz)
    expected="3c89db4edcab7cf1c27bff178882e0f6f27f7afdf54e859fa041fca10febe4c6"
    ;;
  shellcheck-v0.11.0.linux.x86_64.tar.xz)
    expected="8c3be12b05d5c177a04c29e3c78ce89ac86f1595681cab149b65b97c4e227198"
    ;;
  shellcheck-v0.11.0.linux.aarch64.tar.xz)
    expected="12b331c1d2db6b9eb13cfca64306b1b157a86eb69db83023e261eaa7e7c14588"
    ;;
  *)
    printf 'install-shellcheck: no checksum for %s; update digests with the spec\n' \
      "$asset" >&2
    exit 1
    ;;
esac

workdir="$(mktemp -d "${TMPDIR:-/tmp}/vc-shellcheck.XXXXXX")"
cleanup() {
  rm -rf -- "$workdir"
}
trap cleanup EXIT

tarball="${workdir}/${asset}"
url="https://github.com/koalaman/shellcheck/releases/download/v${version}/${asset}"
curl --fail --silent --show-error --location --proto '=https' --tlsv1.2 \
  --output "$tarball" "$url"

got=""
if command -v sha256sum >/dev/null 2>&1; then
  got="$(sha256sum "$tarball" | cut -d ' ' -f1)"
elif command -v shasum >/dev/null 2>&1; then
  got="$(shasum -a 256 "$tarball" | cut -d ' ' -f1)"
else
  printf 'install-shellcheck: need sha256sum or shasum\n' >&2
  exit 1
fi
if [ "$got" != "$expected" ]; then
  printf 'install-shellcheck: checksum mismatch for %s\n' "$asset" >&2
  printf 'expected %s\ngot      %s\n' "$expected" "$got" >&2
  exit 1
fi

tar -xJf "$tarball" -C "$workdir"
extracted="${workdir}/shellcheck-v${version}/shellcheck"
if [ ! -f "$extracted" ]; then
  printf 'install-shellcheck: archive did not contain shellcheck-v%s/shellcheck\n' \
    "$version" >&2
  exit 1
fi

bindir="${SHELLCHECK_INSTALL_DIR:-${HOME}/.local/bin}"
mkdir -p "$bindir"
install -m 0755 "$extracted" "${bindir}/shellcheck"

report="$("${bindir}/shellcheck" --version)"
case "$report" in
  *"version: ${version}"*)
    ;;
  *)
    printf 'install-shellcheck: installed binary is not %s\n%s\n' "$version" "$report" >&2
    exit 1
    ;;
esac

if [ -n "${GITHUB_PATH:-}" ]; then
  printf '%s\n' "$bindir" >>"$GITHUB_PATH"
fi
printf 'installed %s to %s/shellcheck\n' "$spec" "$bindir"
