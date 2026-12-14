#!/usr/bin/env bash
# The apt repository's signing step (#1515, part of #1511): sign
# and verify an apt tree's Release files with the repository's
# dedicated GPG key.
#
# Two verbs:
#
#   scripts/apt-sign.sh sign [--key-file <path>] <tree>
#     For every Release the tree carries — each
#     dists/<suite>/Release, and the root-level Release a flat
#     repository rides (#1516, the release assets' own index) —
#     write InRelease
#     (the cleartext-signed copy apt fetches first) and
#     Release.gpg (the detached signature). The key comes from
#     the --key-file (an armored private key in hand — the
#     machinery proof's throwaway key, a local build) or the
#     MSKS_APT_SIGNING_KEY environment variable (the GitHub
#     Actions secret, the release job's shape). The key imports
#     into a throwaway GPG home the run removes on exit, so the
#     signing never touches or leaves anything in the agent's
#     own keyring, and the private half never lands on disk
#     outside the secret's own channel.
#
#   scripts/apt-sign.sh verify <tree> <public-key-file>
#     Prove every InRelease and Release.gpg verifies against the
#     named public half — the release proof (the committed
#     bootstrap/msks-release-key.asc, the bytes the Pages site
#     serves) and the machinery proof (a throwaway key's half)
#     both run this verb.
#
# Signing with the secret never echoes the key material: the
# import reads the environment directly, and every gpg child's
# own words ride only a failure's message.
set -euo pipefail

cd "$(dirname "$0")"
ROOT="$(cd .. && pwd -P)"
cd "$ROOT"

die() {
  echo "apt-sign: $1" >&2
  exit 1
}

say() {
  echo "apt-sign: $1"
}

# The suites' Release files under one tree, in order: one per
# dists/<suite>/ directory, the tree #1516's publisher lands.
releases() {
  local tree=$1
  {
    [ -f "$tree/Release" ] && printf '%s\n' "$tree/Release"
    find "$tree/dists" -mindepth 2 -maxdepth 2 -name Release \
      2>/dev/null || true
  } | LC_ALL=C sort
}

# One throwaway GPG home per run: the trap removes it, so a
# killed run leaves no key material behind.
signing_home() {
  GNUPGHOME=$(mktemp -d)
  chmod 700 "$GNUPGHOME"
  export GNUPGHOME
  trap 'rm -rf "$GNUPGHOME"' EXIT
}

# The fingerprint of the (only) secret key the home holds: the
# signing user, resolved once so both signature shapes agree.
signing_fpr() {
  gpg --batch --list-secret-keys --with-colons |
    awk -F: '/^fpr/ {print $10; exit}'
}

import_key() {
  local source=$1 output
  if [ -n "$source" ]; then
    if ! output=$(gpg --batch --import "$source" 2>&1); then
      die "the key at $source did not import: $output"
    fi
  else
    if ! output=$(gpg --batch --import 2>&1); then
      die "the key from the environment did not import: $output"
    fi
  fi
}

sign_tree() {
  local key_file=${1:-}
  local tree=${2:-}
  [ -n "$tree" ] || die "sign: name the tree (dists/ or a flat Release)"
  if [ ! -d "$tree/dists" ] && [ ! -f "$tree/Release" ]; then
    die "sign: $tree holds neither dists/ nor a flat Release — nothing to sign"
  fi
  if [ -z "$key_file" ] && [ -z "${MSKS_APT_SIGNING_KEY:-}" ]; then
    die "sign: no key — pass --key-file or set MSKS_APT_SIGNING_KEY"
  fi

  signing_home
  if [ -n "$key_file" ]; then
    [ -f "$key_file" ] || die "sign: no such key file: $key_file"
    import_key "$key_file"
  else
    printf '%s\n' "$MSKS_APT_SIGNING_KEY" | import_key ""
  fi
  local fpr
  fpr=$(signing_fpr)
  [ -n "$fpr" ] || die "sign: the key did not import"

  local release suite count=0 output
  while IFS= read -r release; do
    suite=$(basename "$(dirname "$release")")
    # --yes: a re-run (a re-cut tag) rewrites the signatures it
    # already wrote; a batch gpg refuses to overwrite otherwise.
    if ! output=$(gpg --batch --yes --pinentry-mode loopback \
      --local-user "$fpr" --detach-sign --armor \
      --output "${release}.gpg" "$release" 2>&1); then
      die "signing $suite's Release.gpg failed: $output"
    fi
    if ! output=$(gpg --batch --yes --pinentry-mode loopback \
      --local-user "$fpr" --clearsign \
      --output "${release%Release}InRelease" \
      "$release" 2>&1); then
      die "signing $suite's InRelease failed: $output"
    fi
    count=$((count + 1))
  done < <(releases "$tree")
  [ "$count" -gt 0 ] || die "sign: no dists/*/Release under $tree"
  say "signed $count suite(s) with $fpr"
}

verify_tree() {
  local tree=${1:-} public=${2:-}
  [ -n "$tree" ] || die "verify: name the tree"
  [ -n "$public" ] || die "verify: name the public key file"
  [ -f "$public" ] || die "verify: no such key file: $public"
  if [ ! -d "$tree/dists" ] && [ ! -f "$tree/Release" ]; then
    die "verify: $tree holds neither dists/ nor a flat Release — nothing to verify"
  fi

  signing_home
  import_key "$public"

  local release suite count=0 output
  while IFS= read -r release; do
    suite=$(basename "$(dirname "$release")")
    [ -f "${release%Release}InRelease" ] ||
      die "verify: $suite holds no InRelease"
    [ -f "${release}.gpg" ] ||
      die "verify: $suite holds no Release.gpg"
    if ! output=$(gpg --batch --verify "${release}.gpg" \
      "$release" 2>&1); then
      die "verify: $suite's Release.gpg does not verify: $output"
    fi
    if ! output=$(gpg --batch --verify \
      "${release%Release}InRelease" 2>&1); then
      die "verify: $suite's InRelease does not verify: $output"
    fi
    count=$((count + 1))
  done < <(releases "$tree")
  [ "$count" -gt 0 ] || die "verify: no dists/*/Release under $tree"
  say "verified $count suite(s) against $(basename "$public")"
}

case ${1:-} in
sign)
  shift
  key_file=""
  if [ "${1:-}" = "--key-file" ]; then
    key_file=$2
    shift 2
  fi
  sign_tree "$key_file" "${1:-}"
  ;;
verify)
  shift
  verify_tree "${1:-}" "${2:-}"
  ;;
*)
  die "usage: apt-sign.sh sign [--key-file <key>] <tree> | apt-sign.sh verify <tree> <public-key>"
  ;;
esac
