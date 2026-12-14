#!/usr/bin/env bash
# The dnf repository's signing step (#1521, part of #1521's
# publish): sign and verify a repository tree's repomd.xml with
# the repository's dedicated GPG key — the same key the apt tree
# signs with (#1515), so a host imports one key for both
# package managers and the rotation runbook stays one runbook.
# The secret keeps its apt-era name (MSKS_APT_SIGNING_KEY).
#
# Two verbs:
#
#   scripts/rpm-sign.sh sign [--key-file <path>] <repo-dir>
#     Signs <repo-dir>/repodata/repomd.xml into repomd.xml.asc
#     (the detached armored signature dnf's repo_gpgcheck
#     verifies before it trusts the metadata's package digests —
#     the same chain of trust the apt tree's signed Release
#     holds). The key comes from the --key-file (an armored
#     private key in hand — the machinery proof's throwaway key,
#     a local build) or the MSKS_APT_SIGNING_KEY environment
#     variable (the GitHub Actions secret, the release job's
#     shape). The key imports into a throwaway GPG home the run
#     removes on exit, so the signing never touches or leaves
#     anything in the agent's own keyring, and the private half
#     never lands on disk outside the secret's own channel.
#
#   scripts/rpm-sign.sh verify <repo-dir> <public-key-file>
#     Prove the repomd.xml.asc verifies against the named public
#     half — the release proof (the committed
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
  echo "rpm-sign: $1" >&2
  exit 1
}

say() {
  echo "rpm-sign: $1"
}

signing_home() {
  GNUPGHOME=$(mktemp -d)
  chmod 700 "$GNUPGHOME"
  export GNUPGHOME
  trap 'rm -rf "$GNUPGHOME"' EXIT
}

# The fingerprint of the (only) secret key the home holds: the
# signing user, resolved once.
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

repomd_of() {
  local repo=$1
  local repomd="$repo/repodata/repomd.xml"
  [ -f "$repomd" ] ||
    die "no repodata/repomd.xml under $repo — build the repository first (scripts/rpm-repo.sh)"
  printf '%s' "$repomd"
}

sign_tree() {
  local key_file=${1:-}
  local repo=${2:-}
  [ -n "$repo" ] || die "sign: name the repository directory"
  if [ -z "$key_file" ] && [ -z "${MSKS_APT_SIGNING_KEY:-}" ]; then
    die "sign: no key — pass --key-file or set MSKS_APT_SIGNING_KEY"
  fi

  local repomd
  repomd="$(repomd_of "$repo")"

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

  # --yes: a re-run (a re-cut tag) rewrites the signature it
  # already wrote; a batch gpg refuses to overwrite otherwise.
  local output
  if ! output=$(gpg --batch --yes --pinentry-mode loopback \
    --local-user "$fpr" --detach-sign --armor \
    --output "${repomd}.asc" "$repomd" 2>&1); then
    die "signing the repomd.xml.asc failed: $output"
  fi
  say "signed ${repomd}.asc with $fpr"
}

verify_tree() {
  local repo=${1:-} public=${2:-}
  [ -n "$repo" ] || die "verify: name the repository directory"
  [ -n "$public" ] || die "verify: name the public key file"
  [ -f "$public" ] || die "verify: no such key file: $public"

  local repomd
  repomd="$(repomd_of "$repo")"
  [ -f "${repomd}.asc" ] ||
    die "verify: the repodata carries no repomd.xml.asc"

  signing_home
  import_key "$public"

  local output
  if ! output=$(gpg --batch --verify "${repomd}.asc" "$repomd" 2>&1); then
    die "verify: the repomd.xml.asc does not verify: $output"
  fi
  say "verified ${repomd}.asc against $(basename "$public")"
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
  die "usage: rpm-sign.sh sign [--key-file <key>] <repo-dir> | rpm-sign.sh verify <repo-dir> <public-key>"
  ;;
esac
