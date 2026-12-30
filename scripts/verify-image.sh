#!/usr/bin/env bash
# Verify the keyless cosign signature of a container image before deploying it.
#
# CI signs every published image with an OIDC identity bound to this
# repository's workflow. This script resolves an image reference to its digest
# and checks that the digest was signed from that workflow, so a tampered or
# untrusted image fails here instead of at `docker compose up`.
#
# Usage:
#   scripts/verify-image.sh [image[:tag]]
#
# Environment:
#   IMAGE         (positional) image to verify. Defaults to TELEBOT_IMAGE, then
#                 to ghcr.io/<owner>/<name>:latest derived from the git remote.
#   REPOSITORY    GitHub owner/name of the signing identity. Defaults to the
#                 git remote.
#   WORKFLOW      Workflow file bound to the identity (default: ci-cd.yml).
#
# Requires cosign v2 or newer and Docker with buildx.
set -euo pipefail

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

workflow="${WORKFLOW:-ci-cd.yml}"
repository="${REPOSITORY:-}"
if [[ -z "$repository" ]]; then
  remote="$(git -C "$repo_root" remote get-url origin 2>/dev/null || true)"
  repository="$(printf '%s' "$remote" \
    | sed -E 's#^(https://github\.com/|git@github\.com:)##; s#\.git$##')"
fi
if [[ -z "$repository" || "$repository" != */* ]]; then
  echo "Could not determine the repository; set REPOSITORY=owner/name." >&2
  exit 2
fi

default_image="ghcr.io/${repository,,}:latest"
# Strip any digest from the input so the reference is not doubled below.
image="${1:-${TELEBOT_IMAGE:-$default_image}}"
image_base="${image%@*}"

for tool in docker cosign; do
  if ! command -v "$tool" >/dev/null 2>&1; then
    echo "$tool is required but not installed." >&2
    exit 2
  fi
done

digest="$(docker buildx imagetools inspect "$image" \
  --format '{{json .Manifest.Digest}}' | tr -d '"')"
if [[ "$digest" != sha256:* ]]; then
  echo "Could not resolve a digest for $image (got: ${digest:-nothing})." >&2
  exit 1
fi

# Escape regex metacharacters in the repository and workflow names.
esc_repository="${repository//./\\.}"
esc_workflow="${workflow//./\\.}"
identity_regex="(?i)^https://github\\.com/${esc_repository}/\\.github/workflows/${esc_workflow}@.+$"

echo "Verifying signature for ${image} (${digest})"
cosign verify "${image_base}@${digest}" \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com \
  --certificate-identity-regexp "$identity_regex" >/dev/null

echo "OK: signature verified for ${image_base}@${digest}"
echo "Pin it with: TELEBOT_IMAGE=${image_base}@${digest} docker compose up -d"
