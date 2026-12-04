#!/usr/bin/env bash
# Decrypts a SOPS-encrypted JSON or YAML file into scoped environment variables,
# masks every value in GitHub Actions logs, unsets SOPS_AGE_KEY, runs the given
# command, and cleans up temporary files on exit.
#
# Usage: with-sops-env.sh <encrypted-file> -- <command> [args...]
set -euo pipefail

if [[ $# -lt 3 || "$2" != "--" ]]; then
  echo "Usage: $0 <encrypted-file> -- <command> [args...]" >&2
  exit 2
fi

encrypted_file="$1"
shift 2

if [[ ! -f "$encrypted_file" ]]; then
  echo "Encrypted SOPS file not found: $encrypted_file" >&2
  exit 1
fi
if [[ -z "${SOPS_AGE_KEY:-}" ]]; then
  echo "SOPS_AGE_KEY must be set in the environment." >&2
  exit 1
fi

umask 077
tmp_dir="$(mktemp -d "${RUNNER_TEMP:-/tmp}/h6opc-sops-env.XXXXXXXX")"
trap 'rm -rf "$tmp_dir"' EXIT

case "$encrypted_file" in
  *.json|*.json.sops) input_type="json" ;;
  *.yaml|*.yml|*.yaml.sops|*.yml.sops) input_type="yaml" ;;
  *)
    echo "Unsupported SOPS file extension (expected .json/.yaml/.yml[.sops]): $encrypted_file" >&2
    exit 1
    ;;
esac

sops decrypt --input-type "$input_type" --output-type json "$encrypted_file" > "${tmp_dir}/secrets.json"
unset SOPS_AGE_KEY

# Validate top-level key names and export values safely via Python to avoid eval injection.
python3 -I - "${tmp_dir}/secrets.json" "$@" <<'PY'
import json
import os
import re
import subprocess
import sys

secret_path = sys.argv[1]
command = sys.argv[2:]
with open(secret_path, 'r', encoding='utf-8') as fh:
    data = json.load(fh)
os.unlink(secret_path)

if not isinstance(data, dict):
    sys.exit('Decrypted SOPS payload must be a top-level mapping/object.')

env = dict(os.environ)
env.pop('SOPS_AGE_KEY', None)
key_re = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*$')
for key, value in data.items():
    if not key_re.match(str(key)):
        sys.exit(f'Invalid environment variable name in SOPS payload: {key!r}')
    if value is None:
        continue
    text = value if isinstance(value, str) else json.dumps(value)
    if text:
        for line in text.splitlines():
            if line:
                print(f'::add-mask::{line}', flush=True)
    env[key] = text

result = subprocess.run(command, env=env)
sys.exit(result.returncode)
PY
