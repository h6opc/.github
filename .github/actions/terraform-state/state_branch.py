#!/usr/bin/env python3
"""Manage SOPS-encrypted Terraform state on a dedicated GitHub orphan branch.

Implements the h6opc / kb/terraform-ci-state.html three-stage contract:
  1. fetch   - Read orphan branch HEAD SHA and decrypt *.tfstate.sops to local
               backend files under umask 077, saving a baseline copy.
  2. prepare - Seal local terraform.tfstate files as SOPS binary JSON envelopes,
               verify canonical age recipients, and package a checkpoint bundle
               (no GitHub write token required).
  3. commit  - Run in an isolated checkpoint job with contents:write and NO
               SOPS_AGE_KEY: re-verify bundle digests and SOPS envelopes against
               trusted CLI recipients, preserve sibling paths via base_tree, and
               advance refs/heads/<branch> via strict CAS (force=false).
  4. push    - Local-operator convenience combining prepare + commit.
"""

import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request

SHA_RE = re.compile(r'^[0-9a-f]{40}$')
REPO_RE = re.compile(r'^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$')
BRANCH_RE = re.compile(r'^[A-Za-z0-9._/-]+$')
AGE_RECIPIENT_RE = re.compile(r'^age1[0-9a-z]{58,}$')
SOPS_ENC_RE = re.compile(
    r'^ENC\[AES256_GCM,data:([A-Za-z0-9+/=]+),iv:([A-Za-z0-9+/=]+),tag:([A-Za-z0-9+/=]+),type:str\]$'
)
SOPS_VERSION_RE = re.compile(r'^3\.[0-9]+\.[0-9]+$')
SOPS_TIMESTAMP_RE = re.compile(r'^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$')
AGE_ARMOR_RE = re.compile(
    r'^-----BEGIN AGE ENCRYPTED FILE-----\n[A-Za-z0-9+/=\n]+\n-----END AGE ENCRYPTED FILE-----\n?$'
)

REQUEST_FILE = 'checkpoint-request.json'
BEFORE_APPLY_DIR = 'before-apply'
API_ROOT = 'https://api.github.com'


class StateBranchError(ValueError):
    """Raised when a Terraform state branch invariant or CAS check fails."""


def require(condition, message):
    if not condition:
        raise StateBranchError(message)


def parse_json_strict(raw_bytes):
    text = raw_bytes.decode('utf-8') if isinstance(raw_bytes, (bytes, bytearray)) else str(raw_bytes)

    def no_dups(pairs):
        out = {}
        for key, value in pairs:
            require(key not in out, f'Duplicate JSON key: {key!r}')
            out[key] = value
        return out

    try:
        return json.loads(text, object_pairs_hook=no_dups)
    except json.JSONDecodeError as exc:
        raise StateBranchError(f'Invalid JSON payload: {exc}') from exc


def write_github_output(name, value):
    out_path = os.environ.get('GITHUB_OUTPUT', '').strip()
    if not out_path:
        return
    text = str(value)
    require('\n' not in text and '\r' not in text, f'Invalid multiline output value for {name}')
    with open(out_path, 'a', encoding='utf-8') as fh:
        fh.write(f'{name}={text}\n')


def validate_repo(repo):
    text = str(repo or '').strip()
    require(bool(REPO_RE.fullmatch(text)), f'Invalid repository name: {text!r}')
    return text


def validate_branch(branch):
    text = str(branch or '').strip()
    require(
        bool(BRANCH_RE.fullmatch(text))
        and not text.startswith('/')
        and not text.endswith('/')
        and '//' not in text
        and '..' not in text.split('/'),
        f'Invalid branch name: {text!r}',
    )
    return text


def validate_rel_dir(path_str, *, allow_dot=True):
    text = str(path_str or '').strip()
    if text == '.':
        require(allow_dot, 'Root "." is not permitted here')
        return '.'
    require(bool(text) and not text.startswith('/') and '\\' not in text, f'Invalid relative directory: {text!r}')
    parts = text.split('/')
    for part in parts:
        require(part not in ('', '.', '..'), f'Unsafe relative path segment in {text!r}')
    return '/'.join(parts)


def validate_rel_file(path_str):
    return validate_rel_dir(path_str, allow_dot=False)


def parse_recipients(recipients_arg):
    raw = [item.strip() for item in re.split(r'[,\s]+', str(recipients_arg or '').strip()) if item.strip()]
    require(bool(raw), 'At least one canonical age1... recipient is required')
    seen = []
    for item in raw:
        require(bool(AGE_RECIPIENT_RE.fullmatch(item)), f'Invalid age recipient: {item!r}')
        if item not in seen:
            seen.append(item)
    return seen


def parse_mappings(spec, *, allow_dot=True):
    """Parse comma/newline-separated 'path' or 'local=branch' entries."""
    entries = [line.strip() for line in re.split(r'[,\n]+', str(spec or '').strip()) if line.strip()]
    mappings = []
    branch_seen = set()
    local_seen = set()
    for entry in entries:
        if '=' in entry:
            local_part, branch_part = entry.split('=', 1)
        else:
            local_part, branch_part = entry, entry
        local_norm = validate_rel_dir(local_part, allow_dot=allow_dot)
        branch_norm = validate_rel_dir(branch_part, allow_dot=allow_dot)
        require(local_norm not in local_seen, f'Duplicate local mapping: {local_norm!r}')
        require(branch_norm not in branch_seen, f'Duplicate branch mapping: {branch_norm!r}')
        local_seen.add(local_norm)
        branch_seen.add(branch_norm)
        mappings.append((local_norm, branch_norm))
    return mappings


def branch_state_path(branch_dir):
    return 'terraform.tfstate.sops' if branch_dir == '.' else f'{branch_dir}/terraform.tfstate.sops'


def local_state_path(work_dir, local_dir):
    base = Path(work_dir)
    return (base / 'terraform.tfstate') if local_dir == '.' else (base / local_dir / 'terraform.tfstate')


def validate_sops_binary_envelope(raw_bytes, expected_recipients):
    """Verify a SOPS binary-mode JSON envelope and exact age recipient set."""
    doc = parse_json_strict(raw_bytes)
    require(isinstance(doc, dict), 'Encrypted state envelope must be a JSON object')
    require(
        set(doc.keys()) == {'data', 'sops'},
        f'Encrypted state must use binary mode (top-level keys data+sops only), got {sorted(doc.keys())}',
    )
    meta = doc['sops']
    require(isinstance(meta, dict), 'SOPS metadata must be an object')

    required_meta = {'age', 'lastmodified', 'mac', 'version'}
    allowed_meta = required_meta | {'kms', 'gcp_kms', 'azure_kv', 'hc_vault', 'pgp', 'unencrypted_suffix'}
    require(required_meta <= set(meta.keys()) <= allowed_meta, f'Unexpected SOPS metadata keys: {sorted(meta.keys())}')

    for disallowed in ('kms', 'gcp_kms', 'azure_kv', 'hc_vault', 'pgp'):
        require(not meta.get(disallowed), f'Unexpected SOPS recipient backend: {disallowed}')
    require(
        meta.get('unencrypted_suffix', '_unencrypted') == '_unencrypted',
        'Unexpected SOPS unencrypted_suffix policy',
    )
    require(
        isinstance(meta['version'], str) and bool(SOPS_VERSION_RE.fullmatch(meta['version'])),
        f'Invalid SOPS version: {meta["version"]!r}',
    )
    require(
        isinstance(meta['lastmodified'], str) and bool(SOPS_TIMESTAMP_RE.fullmatch(meta['lastmodified'])),
        f'Invalid SOPS lastmodified timestamp: {meta["lastmodified"]!r}',
    )

    for label, value in (('data', doc['data']), ('sops.mac', meta['mac'])):
        require(isinstance(value, str), f'SOPS {label} must be a string')
        match = SOPS_ENC_RE.fullmatch(value)
        require(match is not None, f'Invalid SOPS AES256_GCM encoding in {label}')
        for part in match.groups():
            try:
                decoded = base64.b64decode(part, validate=True)
            except Exception as exc:
                raise StateBranchError(f'Invalid base64 in SOPS {label}: {exc}') from exc
            require(bool(decoded), f'Empty encrypted component in SOPS {label}')

    age_entries = meta['age']
    require(isinstance(age_entries, list) and len(age_entries) > 0, 'SOPS metadata must include age recipients')
    actual_recipients = []
    for row in age_entries:
        require(isinstance(row, dict) and set(row.keys()) == {'recipient', 'enc'}, 'Unexpected age entry fields')
        recipient = row['recipient']
        armor = row['enc']
        require(
            isinstance(recipient, str) and bool(AGE_RECIPIENT_RE.fullmatch(recipient)),
            f'Invalid age recipient in envelope: {recipient!r}',
        )
        require(
            isinstance(armor, str) and bool(AGE_ARMOR_RE.fullmatch(armor)),
            'Invalid armored age key block in SOPS envelope',
        )
        body = ''.join(armor.splitlines()[1:-1])
        try:
            require(bool(base64.b64decode(body, validate=True)), 'Empty age key block')
        except Exception as exc:
            raise StateBranchError(f'Invalid base64 in age armor: {exc}') from exc
        actual_recipients.append(recipient)

    require(len(actual_recipients) == len(set(actual_recipients)), 'Duplicate age recipient in SOPS envelope')
    expected_set = set(expected_recipients)
    require(
        set(actual_recipients) == expected_set,
        f'SOPS recipient mismatch: expected {sorted(expected_set)}, got {sorted(set(actual_recipients))}',
    )
    return doc


def sha256_hex(data):
    return hashlib.sha256(data).hexdigest()


class GitHubClient:
    """Minimal stdlib GitHub REST client for orphan branch CAS operations."""

    def __init__(self, repo, token, *, api_root=API_ROOT):
        self.repo = validate_repo(repo)
        self.token = str(token or '').strip()
        require(bool(self.token), 'GH_TOKEN is required for GitHub API operations')
        self.api_root = api_root.rstrip('/')

    def request(self, path, *, method='GET', payload=None, raw=False, allow_404=False):
        url = f'{self.api_root}/repos/{self.repo}/{path.lstrip("/")}'
        headers = {
            'Authorization': f'Bearer {self.token}',
            'Accept': 'application/vnd.github.raw+json' if raw else 'application/vnd.github+json',
            'X-GitHub-Api-Version': '2022-11-28',
            'User-Agent': 'h6opc-terraform-state',
        }
        body = None
        if payload is not None:
            body = json.dumps(payload).encode('utf-8')
            headers['Content-Type'] = 'application/json'
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                data = resp.read()
                return data if raw else json.loads(data.decode('utf-8'))
        except urllib.error.HTTPError as exc:
            if allow_404 and exc.code == 404:
                return None
            detail = exc.read().decode('utf-8', errors='replace')[:400]
            raise StateBranchError(f'GitHub API {method} {path} failed (HTTP {exc.code}): {detail}') from exc

    def get_branch_head(self, branch):
        quoted = urllib.parse.quote(branch, safe='/')
        data = self.request(f'git/ref/heads/{quoted}', allow_404=True)
        if data is None:
            return None
        sha = (data.get('object') or {}).get('sha', '')
        require(bool(SHA_RE.fullmatch(sha)), f'Unexpected ref head SHA for {branch}: {sha!r}')
        return sha

    def get_commit_tree(self, commit_sha):
        data = self.request(f'git/commits/{commit_sha}')
        tree_sha = (data.get('tree') or {}).get('sha', '')
        require(bool(SHA_RE.fullmatch(tree_sha)), f'Unexpected commit tree SHA: {tree_sha!r}')
        return tree_sha

    def get_file_raw(self, path, ref):
        quoted_path = urllib.parse.quote(path, safe='/')
        quoted_ref = urllib.parse.quote(ref, safe='')
        return self.request(f'contents/{quoted_path}?ref={quoted_ref}', raw=True, allow_404=True)

    def create_blob(self, content_bytes):
        data = self.request(
            'git/blobs',
            method='POST',
            payload={'encoding': 'base64', 'content': base64.b64encode(content_bytes).decode('ascii')},
        )
        sha = data.get('sha', '')
        require(bool(SHA_RE.fullmatch(sha)), f'Unexpected blob SHA: {sha!r}')
        return sha

    def create_tree(self, entries, *, base_tree=None):
        payload = {'tree': entries}
        if base_tree is not None:
            payload['base_tree'] = base_tree
        data = self.request('git/trees', method='POST', payload=payload)
        sha = data.get('sha', '')
        require(bool(SHA_RE.fullmatch(sha)), f'Unexpected tree SHA: {sha!r}')
        return sha

    def create_commit(self, message, tree_sha, parents):
        data = self.request(
            'git/commits',
            method='POST',
            payload={'message': message, 'tree': tree_sha, 'parents': parents},
        )
        sha = data.get('sha', '')
        require(bool(SHA_RE.fullmatch(sha)), f'Unexpected commit SHA: {sha!r}')
        return sha

    def create_branch_ref(self, branch, commit_sha):
        self.request(
            'git/refs',
            method='POST',
            payload={'ref': f'refs/heads/{branch}', 'sha': commit_sha},
        )

    def update_branch_ref_cas(self, branch, commit_sha):
        quoted = urllib.parse.quote(branch, safe='/')
        self.request(
            f'git/refs/heads/{quoted}',
            method='PATCH',
            payload={'sha': commit_sha, 'force': False},
        )


def find_sops_bin(explicit=None):
    candidate = explicit or os.environ.get('SOPS_BIN', '').strip() or shutil.which('sops')
    require(bool(candidate), 'sops binary not found on PATH (run setup-sops@v1 first)')
    return candidate


def sops_decrypt_binary(raw_sops_bytes, *, sops_bin):
    require(bool(os.environ.get('SOPS_AGE_KEY', '').strip()), 'SOPS_AGE_KEY is required to decrypt Terraform state')
    env = dict(os.environ)
    env.pop('GH_TOKEN', None)
    env.pop('GITHUB_TOKEN', None)
    with tempfile.NamedTemporaryFile(prefix='h6opc-tfstate-in-', suffix='.json.sops', delete=False) as tf:
        tf_path = tf.name
        tf.write(raw_sops_bytes)
    try:
        os.chmod(tf_path, 0o600)
        proc = subprocess.run(
            [sops_bin, '--config', os.devnull, 'decrypt', '--input-type', 'json', '--output-type', 'binary', tf_path],
            cwd=os.path.dirname(tf_path),
            env=env,
            capture_output=True,
            check=False,
        )
        if proc.returncode != 0:
            err = proc.stderr.decode('utf-8', errors='replace').strip()
            raise StateBranchError(f'sops decrypt failed (exit {proc.returncode}): {err}')
        return proc.stdout
    finally:
        if os.path.exists(tf_path):
            os.unlink(tf_path)


def sops_encrypt_binary(plain_bytes, recipients, *, sops_bin):
    env = dict(os.environ)
    env.pop('GH_TOKEN', None)
    env.pop('GITHUB_TOKEN', None)
    env.pop('SOPS_AGE_KEY', None)
    with tempfile.NamedTemporaryFile(prefix='h6opc-tfstate-plain-', suffix='.tfstate', delete=False) as tf:
        tf_path = tf.name
        tf.write(plain_bytes)
    try:
        os.chmod(tf_path, 0o600)
        proc = subprocess.run(
            [
                sops_bin,
                '--config',
                os.devnull,
                'encrypt',
                '--age',
                ','.join(recipients),
                '--input-type',
                'binary',
                '--output-type',
                'json',
                tf_path,
            ],
            cwd=os.path.dirname(tf_path),
            env=env,
            capture_output=True,
            check=False,
        )
        if proc.returncode != 0:
            err = proc.stderr.decode('utf-8', errors='replace').strip()
            raise StateBranchError(f'sops encrypt failed (exit {proc.returncode}): {err}')
        return proc.stdout
    finally:
        if os.path.exists(tf_path):
            os.unlink(tf_path)


def write_private_file(path, content_bytes):
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    require(not target.is_symlink(), f'Refusing to write through symlink: {target}')
    fd = os.open(str(target), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'wb') as fh:
        fh.write(content_bytes)


def cmd_fetch(args, *, client=None):
    os.umask(0o077)
    repo = validate_repo(args.repo or os.environ.get('GITHUB_REPOSITORY', ''))
    branch = validate_branch(args.branch)
    roots = parse_mappings(args.roots, allow_dot=True)
    require(bool(roots), 'fetch requires --roots')
    expected_recipients = parse_recipients(args.recipients) if args.recipients else None

    if client is None:
        token = os.environ.get('GH_TOKEN', '') or os.environ.get('GITHUB_TOKEN', '')
        client = GitHubClient(repo, token)

    origin_sha = client.get_branch_head(branch)
    if origin_sha is None:
        require(
            args.allow_bootstrap,
            f'Orphan state branch {branch!r} does not exist in {repo}; pass --allow-bootstrap to initialize it',
        )

    fetched_files = {}
    sops_bin = None
    if origin_sha is not None:
        for local_dir, branch_dir in roots:
            rel_state = branch_state_path(branch_dir)
            sealed = client.get_file_raw(rel_state, origin_sha)
            if sealed is None:
                require(
                    args.allow_missing,
                    f'Missing state file {rel_state!r} on {branch}@{origin_sha}; pass --allow-missing to seed it',
                )
                continue
            if expected_recipients is not None:
                validate_sops_binary_envelope(sealed, expected_recipients)
            if args.baseline_dir:
                baseline_target = Path(args.baseline_dir) / rel_state
                write_private_file(baseline_target, sealed)
            if sops_bin is None:
                sops_bin = find_sops_bin(args.sops_bin)
            plaintext = sops_decrypt_binary(sealed, sops_bin=sops_bin)
            dest = local_state_path(args.work_dir, local_dir)
            write_private_file(dest, plaintext)
            fetched_files[rel_state] = sha256_hex(sealed)

    origin_doc = {
        'schema': 1,
        'repository': repo,
        'branch': branch,
        'origin_sha': origin_sha,
        'roots': [{'local': local_dir, 'branch': branch_dir} for local_dir, branch_dir in roots],
        'files': fetched_files,
    }
    origin_path = Path(args.origin_file)
    write_private_file(origin_path, (json.dumps(origin_doc, indent=2, sort_keys=True) + '\n').encode('utf-8'))
    write_github_output('origin-sha', origin_sha or '')
    print(f'Fetched {len(fetched_files)} state file(s) from {repo}@{branch} ({origin_sha or "bootstrap"})')
    return origin_doc


def cmd_prepare(args):
    os.umask(0o077)
    origin_path = Path(args.origin_file)
    require(origin_path.is_file() and not origin_path.is_symlink(), f'Origin file not found: {origin_path}')
    origin = parse_json_strict(origin_path.read_bytes())
    require(isinstance(origin, dict) and origin.get('schema') == 1, 'Invalid checkpoint-origin.json schema')

    repo = validate_repo(origin.get('repository'))
    branch = validate_branch(origin.get('branch'))
    parent = origin.get('origin_sha')
    if parent is not None:
        require(isinstance(parent, str) and bool(SHA_RE.fullmatch(parent)), f'Invalid origin_sha: {parent!r}')

    if args.roots:
        roots = parse_mappings(args.roots, allow_dot=True)
    else:
        raw_roots = origin.get('roots') or []
        require(isinstance(raw_roots, list) and bool(raw_roots), 'No roots recorded in origin file')
        roots = [
            (validate_rel_dir(item['local'], allow_dot=True), validate_rel_dir(item['branch'], allow_dot=True))
            for item in raw_roots
        ]

    recipients = parse_recipients(args.recipients)
    extra_files = parse_mappings(args.extra_files, allow_dot=False) if args.extra_files else []
    sops_bin = find_sops_bin(args.sops_bin)

    out_dir = Path(args.out)
    require(not out_dir.exists() and not out_dir.is_symlink(), f'Bundle output path already exists: {out_dir}')
    out_dir.mkdir(parents=True, mode=0o700)

    manifest_files = {}
    for local_dir, branch_dir in roots:
        src = local_state_path(args.work_dir, local_dir)
        require(src.is_file() and not src.is_symlink(), f'Local Terraform state not found: {src}')
        plain = src.read_bytes()
        # Sanity-check that local state parses as valid JSON before sealing.
        state_obj = parse_json_strict(plain)
        require(isinstance(state_obj, dict) and 'version' in state_obj, f'Invalid Terraform state JSON: {src}')
        sealed = sops_encrypt_binary(plain, recipients, sops_bin=sops_bin)
        validate_sops_binary_envelope(sealed, recipients)
        rel_state = branch_state_path(branch_dir)
        write_private_file(out_dir / rel_state, sealed)
        manifest_files[rel_state] = sha256_hex(sealed)

    for local_rel, branch_rel in extra_files:
        require(not branch_rel.endswith('.sops'), f'Extra public file must not end in .sops: {branch_rel!r}')
        require(branch_rel != REQUEST_FILE and not branch_rel.startswith(f'{BEFORE_APPLY_DIR}/'),
                f'Reserved bundle path: {branch_rel!r}')
        src = Path(args.work_dir) / local_rel
        require(src.is_file() and not src.is_symlink(), f'Extra file not found: {src}')
        payload = src.read_bytes()
        if branch_rel.endswith('.json'):
            parse_json_strict(payload)
        write_private_file(out_dir / branch_rel, payload)
        manifest_files[branch_rel] = sha256_hex(payload)

    if args.baseline_dir and Path(args.baseline_dir).is_dir():
        baseline_root = Path(args.baseline_dir)
        for item in sorted(baseline_root.rglob('*')):
            if item.is_file() and not item.is_symlink():
                rel = item.relative_to(baseline_root).as_posix()
                validate_rel_file(rel)
                write_private_file(out_dir / BEFORE_APPLY_DIR / rel, item.read_bytes())

    release_sha = str(args.release_sha or '').strip()
    if release_sha:
        require(bool(SHA_RE.fullmatch(release_sha)), f'Invalid release SHA: {release_sha!r}')

    message = str(args.message or '').strip()
    if not message:
        suffix = f' ({release_sha[:10]})' if release_sha else ''
        message = f'Checkpoint Terraform state on {branch}{suffix}'

    request = {
        'schema': 1,
        'repository': repo,
        'branch': branch,
        'parent': parent,
        'recipients': recipients,
        'files': manifest_files,
        'commit_message': message,
        'release_sha': release_sha or None,
        'run_id': os.environ.get('GITHUB_RUN_ID') or None,
        'run_attempt': os.environ.get('GITHUB_RUN_ATTEMPT') or None,
    }
    write_private_file(out_dir / REQUEST_FILE, (json.dumps(request, indent=2, sort_keys=True) + '\n').encode('utf-8'))
    print(f'Prepared checkpoint bundle at {out_dir} with {len(manifest_files)} sealed file(s)')
    return request


def load_and_verify_bundle(bundle_dir, *, expected_repo=None, expected_branch=None, trusted_recipients):
    root = Path(bundle_dir)
    require(root.is_dir() and not root.is_symlink(), f'Bundle directory not found: {root}')
    req_path = root / REQUEST_FILE
    require(req_path.is_file() and not req_path.is_symlink(), f'Missing {REQUEST_FILE} in bundle')

    request = parse_json_strict(req_path.read_bytes())
    require(isinstance(request, dict) and request.get('schema') == 1, 'Invalid checkpoint-request.json schema')

    repo = validate_repo(request.get('repository'))
    branch = validate_branch(request.get('branch'))
    if expected_repo:
        require(repo == validate_repo(expected_repo), f'Bundle repository {repo!r} != trusted {expected_repo!r}')
    if expected_branch:
        require(branch == validate_branch(expected_branch), f'Bundle branch {branch!r} != trusted {expected_branch!r}')

    parent = request.get('parent')
    if parent is not None:
        require(isinstance(parent, str) and bool(SHA_RE.fullmatch(parent)), f'Invalid parent SHA: {parent!r}')

    req_recipients = parse_recipients(','.join(request.get('recipients') or []))
    trusted = parse_recipients(','.join(trusted_recipients))
    require(
        set(req_recipients) == set(trusted),
        f'Bundle recipients {sorted(req_recipients)} do not match trusted recipients {sorted(trusted)}',
    )

    files_map = request.get('files')
    require(isinstance(files_map, dict) and bool(files_map), 'Bundle manifest must contain at least one file')

    # Verify every file present in bundle (outside before-apply/) is explicitly manifested and has no symlinks.
    actual_rel_files = set()
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        cur = Path(dirpath)
        require(not cur.is_symlink(), f'Symlink directory in bundle: {cur}')
        rel_dir = cur.relative_to(root).as_posix()
        if rel_dir == BEFORE_APPLY_DIR or rel_dir.startswith(f'{BEFORE_APPLY_DIR}/'):
            continue
        dirnames[:] = [d for d in dirnames if not (rel_dir == '.' and d == BEFORE_APPLY_DIR)]
        for name in filenames:
            full = cur / name
            require(not full.is_symlink(), f'Symlink file in bundle: {full}')
            rel = full.relative_to(root).as_posix()
            if rel == REQUEST_FILE:
                continue
            actual_rel_files.add(rel)

    manifest_keys = {validate_rel_file(k) for k in files_map.keys()}
    require(
        actual_rel_files == manifest_keys,
        f'Bundle files mismatch: actual={sorted(actual_rel_files)}, manifest={sorted(manifest_keys)}',
    )

    contents = {}
    has_state = False
    for rel_path, expected_digest in files_map.items():
        validate_rel_file(rel_path)
        require(
            isinstance(expected_digest, str) and bool(re.fullmatch(r'[0-9a-f]{64}', expected_digest)),
            f'Invalid SHA-256 digest in manifest for {rel_path!r}',
        )
        raw = (root / rel_path).read_bytes()
        actual_digest = sha256_hex(raw)
        require(actual_digest == expected_digest, f'SHA-256 mismatch for {rel_path!r}')
        if rel_path.endswith('.tfstate.sops'):
            validate_sops_binary_envelope(raw, trusted)
            has_state = True
        elif rel_path.endswith('.json'):
            parse_json_strict(raw)
        else:
            raise StateBranchError(f'Unsupported file type in checkpoint bundle: {rel_path!r}')
        contents[rel_path] = raw

    require(has_state, 'Checkpoint bundle must include at least one *.tfstate.sops file')
    message = str(request.get('commit_message') or '').strip()
    require(bool(message), 'Missing commit_message in checkpoint-request.json')
    return repo, branch, parent, message, contents


def cmd_commit(args, *, client=None):
    require(
        not os.environ.get('SOPS_AGE_KEY', '').strip(),
        'commit must run without SOPS_AGE_KEY in the environment (keep checkpoint job secret-free)',
    )
    trusted_recipients = parse_recipients(args.recipients)
    repo, branch, parent, message, contents = load_and_verify_bundle(
        args.bundle,
        expected_repo=args.repo,
        expected_branch=args.branch,
        trusted_recipients=trusted_recipients,
    )

    if client is None:
        token = os.environ.get('GH_TOKEN', '') or os.environ.get('GITHUB_TOKEN', '')
        client = GitHubClient(repo, token)

    live_head = client.get_branch_head(branch)
    if parent is None:
        require(
            live_head is None,
            f'Branch {branch!r} already exists at {live_head}; cannot bootstrap over existing state',
        )
        base_tree = None
    else:
        require(
            live_head == parent,
            f'CAS conflict on {branch!r}: expected {parent}, live HEAD is {live_head}; never force push',
        )
        base_tree = client.get_commit_tree(parent)

    tree_entries = []
    for rel_path in sorted(contents.keys()):
        blob_sha = client.create_blob(contents[rel_path])
        tree_entries.append({'path': rel_path, 'mode': '100644', 'type': 'blob', 'sha': blob_sha})

    new_tree_sha = client.create_tree(tree_entries, base_tree=base_tree)
    if base_tree is not None and new_tree_sha == base_tree:
        write_github_output('commit-sha', parent)
        write_github_output('changed', 'false')
        print(f'State tree unchanged on {repo}@{branch} ({parent}); skipped no-op commit')
        return {'commit_sha': parent, 'changed': False}

    parents = [] if parent is None else [parent]
    commit_sha = client.create_commit(message, new_tree_sha, parents)
    if parent is None:
        client.create_branch_ref(branch, commit_sha)
    else:
        client.update_branch_ref_cas(branch, commit_sha)

    write_github_output('commit-sha', commit_sha)
    write_github_output('changed', 'true')
    print(f'Committed Terraform state checkpoint to {repo}@{branch}: {commit_sha}')
    return {'commit_sha': commit_sha, 'changed': True}


def cmd_push(args, *, client=None):
    with tempfile.TemporaryDirectory(prefix='h6opc-tfstate-push-') as tmp:
        bundle_dir = Path(tmp) / 'bundle'
        prep_args = argparse.Namespace(
            origin_file=args.origin_file,
            roots=args.roots,
            recipients=args.recipients,
            work_dir=args.work_dir,
            extra_files=args.extra_files,
            baseline_dir=args.baseline_dir,
            message=args.message,
            release_sha=args.release_sha,
            sops_bin=args.sops_bin,
            out=str(bundle_dir),
        )
        req = cmd_prepare(prep_args)
        saved_age_key = os.environ.pop('SOPS_AGE_KEY', None)
        try:
            commit_args = argparse.Namespace(
                bundle=str(bundle_dir),
                repo=req['repository'],
                branch=req['branch'],
                recipients=args.recipients,
            )
            return cmd_commit(commit_args, client=client)
        finally:
            if saved_age_key is not None:
                os.environ['SOPS_AGE_KEY'] = saved_age_key


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)

    p_fetch = sub.add_parser('fetch', help='Fetch and decrypt state from an orphan branch')
    p_fetch.add_argument('--repo', default='')
    p_fetch.add_argument('--branch', default='terraform-state')
    p_fetch.add_argument('--roots', required=True)
    p_fetch.add_argument('--work-dir', default='.')
    p_fetch.add_argument('--origin-file', required=True)
    p_fetch.add_argument('--baseline-dir', default='')
    p_fetch.add_argument('--recipients', default='')
    p_fetch.add_argument('--allow-bootstrap', action='store_true')
    p_fetch.add_argument('--allow-missing', action='store_true')
    p_fetch.add_argument('--sops-bin', default='')

    p_prep = sub.add_parser('prepare', help='Seal local state and stage checkpoint bundle')
    p_prep.add_argument('--origin-file', required=True)
    p_prep.add_argument('--roots', default='')
    p_prep.add_argument('--recipients', required=True)
    p_prep.add_argument('--work-dir', default='.')
    p_prep.add_argument('--extra-files', default='')
    p_prep.add_argument('--baseline-dir', default='')
    p_prep.add_argument('--message', default='')
    p_prep.add_argument('--release-sha', default='')
    p_prep.add_argument('--sops-bin', default='')
    p_prep.add_argument('--out', required=True)

    p_commit = sub.add_parser('commit', help='Verify bundle and CAS fast-forward orphan branch')
    p_commit.add_argument('--bundle', required=True)
    p_commit.add_argument('--repo', default='')
    p_commit.add_argument('--branch', default='')
    p_commit.add_argument('--recipients', required=True)

    p_push = sub.add_parser('push', help='Local operator prepare + commit')
    p_push.add_argument('--origin-file', required=True)
    p_push.add_argument('--roots', default='')
    p_push.add_argument('--recipients', required=True)
    p_push.add_argument('--work-dir', default='.')
    p_push.add_argument('--extra-files', default='')
    p_push.add_argument('--baseline-dir', default='')
    p_push.add_argument('--message', default='')
    p_push.add_argument('--release-sha', default='')
    p_push.add_argument('--sops-bin', default='')

    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        if args.command == 'fetch':
            cmd_fetch(args)
        elif args.command == 'prepare':
            cmd_prepare(args)
        elif args.command == 'commit':
            cmd_commit(args)
        elif args.command == 'push':
            cmd_push(args)
    except StateBranchError as exc:
        print(f'ERROR: {exc}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
