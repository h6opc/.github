#!/usr/bin/env bash
# Installs checksum-verified pinned sops and (optionally) age binaries.
set -euo pipefail

SOPS_VERSION="${SOPS_VERSION:-3.13.3}"
INSTALL_AGE="${INSTALL_AGE:-true}"
AGE_VERSION="${AGE_VERSION:-1.4.0}"

verify_sha256() {
  local expected="$1"
  local file="$2"
  if command -v sha256sum >/dev/null 2>&1; then
    printf '%s  %s\n' "$expected" "$file" | sha256sum --check --status
  else
    printf '%s  %s\n' "$expected" "$file" | shasum -a 256 --check --status
  fi
}

os_name="$(uname -s)"
arch_name="$(uname -m)"

case "${os_name}-${arch_name}" in
  Linux-x86_64)
    sops_platform="linux.amd64"
    age_platform="linux-amd64"
    ;;
  Linux-aarch64|Linux-arm64)
    sops_platform="linux.arm64"
    age_platform="linux-arm64"
    ;;
  Darwin-x86_64)
    sops_platform="darwin.amd64"
    age_platform="darwin-amd64"
    ;;
  Darwin-arm64)
    sops_platform="darwin.arm64"
    age_platform="darwin-arm64"
    ;;
  *)
    echo "Unsupported platform for setup-sops: ${os_name}-${arch_name}" >&2
    exit 1
    ;;
esac

sops_checksum() {
  local version="$1"
  local platform="$2"
  case "${version}:${platform}" in
    3.13.3:linux.amd64)  printf '%s' 'e5bec3346a873ae91d871550f3e698c1aad962aff462a080e40f25fde17fef6b' ;;
    3.13.3:linux.arm64)  printf '%s' '53b0abacd38ef1b12a66d6c100956691b9cefce018d91f81e73ddf7438b94d77' ;;
    3.13.3:darwin.amd64) printf '%s' '42162d5cef10b74fcf80a045a70e658d7ce6e63d6ea1be6f347e44015714468d' ;;
    3.13.3:darwin.arm64) printf '%s' 'b97c0d434aab577dc40310e8d22ff9e45eef4c80638ab978daae9b4681c59286' ;;
    *) return 1 ;;
  esac
}

age_checksum() {
  local version="$1"
  local platform="$2"
  case "${version}:${platform}" in
    1.4.0:linux-amd64)  printf '%s' '63d2f666efd5456eff86c956449ecb322f2b6eb6c5a5af4714ebb318650867cd' ;;
    1.4.0:linux-arm64)  printf '%s' '2d6f8a8c3eb30f365103993601a71fce71e57eeccf6a4c43c42192f899eab436' ;;
    1.4.0:darwin-amd64) printf '%s' '1e85787809b37cd1917f67029f47f47ee9c9940545beb1f60e08ee5feac3fade' ;;
    1.4.0:darwin-arm64) printf '%s' '4df1e454ac5385da12332df159e74c1c834cd59aac80dc084d0dcac3a9ce4876' ;;
    *) return 1 ;;
  esac
}

install_sops() {
  local existing
  existing="$(command -v sops || true)"
  if [[ -n "$existing" ]]; then
    if "$existing" --version 2>/dev/null | grep -Fq "sops ${SOPS_VERSION}"; then
      printf '%s' "$existing"
      return 0
    fi
  fi

  local expected
  expected="$(sops_checksum "$SOPS_VERSION" "$sops_platform")" || {
    echo "No pinned SHA-256 digest for sops ${SOPS_VERSION} (${sops_platform})." >&2
    exit 1
  }

  local cache_dir="${RUNNER_TOOL_CACHE:-}/h6opc-sops/${SOPS_VERSION}/${sops_platform}"
  if [[ -n "${RUNNER_TOOL_CACHE:-}" && -x "${cache_dir}/sops" ]]; then
    verify_sha256 "$expected" "${cache_dir}/sops"
    printf '%s\n' "$cache_dir" >> "$GITHUB_PATH"
    printf '%s' "${cache_dir}/sops"
    return 0
  fi

  local target_dir
  target_dir="$(mktemp -d "${RUNNER_TEMP:-/tmp}/h6opc-sops.XXXXXXXX")"
  curl --fail --silent --show-error --location --retry 2 --max-time 300 \
    "https://github.com/getsops/sops/releases/download/v${SOPS_VERSION}/sops-v${SOPS_VERSION}.${sops_platform}" \
    -o "${target_dir}/sops"
  verify_sha256 "$expected" "${target_dir}/sops"
  chmod 0700 "${target_dir}/sops"
  printf '%s\n' "$target_dir" >> "$GITHUB_PATH"
  printf '%s' "${target_dir}/sops"
}

install_age() {
  local existing
  existing="$(command -v age || true)"
  if [[ -n "$existing" ]]; then
    if "$existing" --version 2>/dev/null | grep -Fq "v${AGE_VERSION}"; then
      printf '%s' "$existing"
      return 0
    fi
  fi

  local expected
  expected="$(age_checksum "$AGE_VERSION" "$age_platform")" || {
    echo "No pinned SHA-256 digest for age ${AGE_VERSION} (${age_platform})." >&2
    exit 1
  }

  local tmp_dir target_dir
  tmp_dir="$(mktemp -d "${RUNNER_TEMP:-/tmp}/h6opc-age-dl.XXXXXXXX")"
  target_dir="$(mktemp -d "${RUNNER_TEMP:-/tmp}/h6opc-age.XXXXXXXX")"
  trap 'rm -rf "$tmp_dir"' RETURN

  curl --fail --silent --show-error --location --retry 2 --max-time 300 \
    "https://github.com/FiloSottile/age/releases/download/v${AGE_VERSION}/age-v${AGE_VERSION}-${age_platform}.tar.gz" \
    -o "${tmp_dir}/age.tar.gz"
  verify_sha256 "$expected" "${tmp_dir}/age.tar.gz"
  tar -xzf "${tmp_dir}/age.tar.gz" -C "$tmp_dir"
  install -m 0700 "${tmp_dir}/age/age" "${target_dir}/age"
  install -m 0700 "${tmp_dir}/age/age-keygen" "${target_dir}/age-keygen"
  printf '%s\n' "$target_dir" >> "$GITHUB_PATH"
  printf '%s' "${target_dir}/age"
}

sops_path="$(install_sops)"
age_path=""
if [[ "$INSTALL_AGE" == "true" ]]; then
  age_path="$(install_age)"
fi

action_dir="${ACTION_PATH:-$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)}"
if [[ -n "${GITHUB_OUTPUT:-}" ]]; then
  printf 'sops-path=%s\n' "$sops_path" >> "$GITHUB_OUTPUT"
  printf 'age-path=%s\n' "$age_path" >> "$GITHUB_OUTPUT"
  printf 'helper-script=%s/with-sops-env.sh\n' "$action_dir" >> "$GITHUB_OUTPUT"
  printf 'var-helper-script=%s/decrypt-sops-var.sh\n' "$action_dir" >> "$GITHUB_OUTPUT"
fi
