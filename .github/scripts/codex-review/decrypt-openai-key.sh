#!/usr/bin/env bash
# Decrypts OPENAI_API_KEY from a repository-owned SOPS JSON file at a trusted SHA.
set -euo pipefail

[[ "${KEY_FILE:-}" =~ ^[a-zA-Z0-9._/-]+\.json\.sops$ && "$KEY_FILE" != /* && "$KEY_FILE" != *..* ]] || {
  echo 'Invalid openai-key-sops-path: must be a safe repository-relative *.json.sops path.' >&2
  exit 1
}
[[ "${TRUSTED_REF:-}" =~ ^[a-f0-9]{40}$ ]] || {
  echo 'TRUSTED_REF must be a 40-character hexadecimal commit SHA.' >&2
  exit 1
}
[[ -n "${SOPS_AGE_KEY:-}" ]] || {
  echo 'SOPS_AGE_KEY is required when openai-key-sops-path is set.' >&2
  exit 1
}

sops_bin="${SOPS_BIN:-}"
if [[ -z "$sops_bin" ]]; then
  sops_bin="$(command -v sops || true)"
fi
if [[ -z "$sops_bin" ]]; then
  case "${RUNNER_OS:-$(uname -s)}-${RUNNER_ARCH:-$(uname -m)}" in
    Linux-X64|Linux-x86_64)
      platform=linux.amd64
      digest=e5bec3346a873ae91d871550f3e698c1aad962aff462a080e40f25fde17fef6b
      ;;
    Linux-ARM64|Linux-aarch64)
      platform=linux.arm64
      digest=53b0abacd38ef1b12a66d6c100956691b9cefce018d91f81e73ddf7438b94d77
      ;;
    macOS-ARM64|Darwin-arm64)
      platform=darwin.arm64
      digest=b97c0d434aab577dc40310e8d22ff9e45eef4c80638ab978daae9b4681c59286
      ;;
    macOS-X64|Darwin-x86_64)
      platform=darwin.amd64
      digest=42162d5cef10b74fcf80a045a70e658d7ce6e63d6ea1be6f347e44015714468d
      ;;
    *)
      echo 'Unsupported runner platform for SOPS credential decryption.' >&2
      exit 1
      ;;
  esac
fi

umask 077
tmp_dir="$(mktemp -d "${RUNNER_TEMP:-/tmp}/h6opc-review-sops.XXXXXXXX")"
trap 'rm -rf "$tmp_dir"' EXIT

(
  unset SOPS_AGE_KEY
  gh api -H 'Accept: application/vnd.github.raw+json' \
    "repos/${GITHUB_REPOSITORY}/contents/${KEY_FILE}?ref=${TRUSTED_REF}" > "$tmp_dir/key.json.sops"
  if [[ -z "$sops_bin" ]]; then
    unset GH_TOKEN
    version=3.13.3
    curl --fail --silent --show-error --location --retry 2 --max-time 120 \
      "https://github.com/getsops/sops/releases/download/v${version}/sops-v${version}.${platform}" \
      -o "$tmp_dir/sops"
    if command -v sha256sum >/dev/null 2>&1; then
      printf '%s  %s\n' "$digest" "$tmp_dir/sops" | sha256sum --check --status
    else
      printf '%s  %s\n' "$digest" "$tmp_dir/sops" | shasum -a 256 --check --status
    fi
    chmod 0700 "$tmp_dir/sops"
  fi
)

if [[ -z "$sops_bin" ]]; then
  sops_bin="$tmp_dir/sops"
fi

unset GH_TOKEN
"$sops_bin" decrypt --input-type json --output-type json "$tmp_dir/key.json.sops" \
  | jq -er '.OPENAI_API_KEY | select(type == "string" and test("^[A-Za-z0-9._-]+$"))' \
  | (
      unset SOPS_AGE_KEY
      IFS= read -r token
      printf '::add-mask::%s\n' "$token"
      printf 'key=%s\n' "$token" >> "$GITHUB_OUTPUT"
    )
