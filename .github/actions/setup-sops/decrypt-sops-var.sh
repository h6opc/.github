#!/usr/bin/env bash
# Decrypts a SOPS-encrypted JSON string stored in an environment variable
# (for example a GitHub Org Variable like INFRA_LITELINK_SOPS) into a
# 0600 JSON file (for example a temporary Terraform -var-file), masking all
# string leaf values in GitHub Actions logs.
#
# Usage: decrypt-sops-var.sh <ENV_VAR_NAME> <OUTPUT_JSON_PATH>
set -euo pipefail

if [[ $# -ne 2 ]]; then
  echo "Usage: $0 <ENV_VAR_NAME> <OUTPUT_JSON_PATH>" >&2
  exit 2
fi

var_name="$1"
output_path="$2"

if [[ ! "$var_name" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]]; then
  echo "Invalid environment variable name: $var_name" >&2
  exit 2
fi
if [[ -z "${SOPS_AGE_KEY:-}" ]]; then
  echo "SOPS_AGE_KEY must be set in the environment." >&2
  exit 1
fi

ciphertext="${!var_name:-}"
if [[ -z "$ciphertext" ]]; then
  echo "Environment variable $var_name is empty or unset." >&2
  exit 1
fi

umask 077
tmp_dir="$(mktemp -d "${RUNNER_TEMP:-/tmp}/h6opc-sops-var.XXXXXXXX")"
trap 'rm -rf "$tmp_dir"' EXIT

printf '%s\n' "$ciphertext" > "${tmp_dir}/input.json.sops"
sops decrypt --input-type json --output-type json "${tmp_dir}/input.json.sops" > "${tmp_dir}/decrypted.json"
unset SOPS_AGE_KEY

python3 -I - "${tmp_dir}/decrypted.json" "$output_path" <<'PY'
import json
import os
import sys

src_path, dst_path = sys.argv[1], sys.argv[2]
with open(src_path, 'r', encoding='utf-8') as fh:
    data = json.load(fh)
os.unlink(src_path)

if not isinstance(data, dict):
    sys.exit('Decrypted SOPS variable payload must be a JSON object.')

def mask_values(node):
    if isinstance(node, dict):
        for v in node.values():
            mask_values(v)
    elif isinstance(node, list):
        for v in node:
            mask_values(v)
    elif isinstance(node, str) and node:
        for line in node.splitlines():
            if line:
                print(f'::add-mask::{line}', flush=True)

mask_values(data)

parent = os.path.dirname(os.path.abspath(dst_path))
if parent:
    os.makedirs(parent, exist_ok=True)
if os.path.islink(dst_path):
    sys.exit(f'Refusing to write decrypted JSON through symlink: {dst_path}')

fd = os.open(dst_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(fd, 'w', encoding='utf-8') as out:
    json.dump(data, out, indent=2, sort_keys=True)
    out.write('\n')
PY
