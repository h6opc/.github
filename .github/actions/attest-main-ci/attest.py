#!/usr/bin/env python3
"""Attest commit SHA, branch HEAD, and passing main CI before releasing."""

import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request

SHA_RE = re.compile(r'^[0-9a-f]{40}$', re.IGNORECASE)
BRANCH_RE = re.compile(r'^[A-Za-z0-9._/-]+$')


class AttestationError(ValueError):
    """Raised when a release attestation invariant fails."""


def parse_bool(value, default=False):
    if value is None or str(value).strip() == '':
        return default
    return str(value).strip().lower() in {'1', 'true', 'yes', 'on'}


def validate_sha(value, label='SHA'):
    text = str(value or '').strip()
    if not SHA_RE.fullmatch(text):
        raise AttestationError(f'Invalid {label}: expected 40-char hex SHA, got {text!r}')
    return text.lower()


def validate_ci_run(
    run,
    *,
    expected_sha,
    expected_repo_id,
    branch,
    workflow_path,
    allowed_events,
    expected_run_id=None,
):
    if not isinstance(run, dict):
        raise AttestationError('CI workflow run payload must be a JSON object.')
    if expected_run_id is not None and run.get('id') != expected_run_id:
        raise AttestationError(f'CI run ID mismatch: expected {expected_run_id}, got {run.get("id")}')
    repo_id = (run.get('repository') or {}).get('id')
    head_repo_id = (run.get('head_repository') or {}).get('id')
    if repo_id != expected_repo_id or head_repo_id != expected_repo_id:
        raise AttestationError(
            f'CI run repository mismatch: expected {expected_repo_id}, '
            f'got repo={repo_id}, head_repo={head_repo_id}'
        )
    run_sha = str(run.get('head_sha') or '').lower()
    if run_sha != expected_sha.lower():
        raise AttestationError(f'CI run head_sha {run_sha!r} does not match release SHA {expected_sha!r}')
    if run.get('head_branch') != branch:
        raise AttestationError(f'CI run branch {run.get("head_branch")!r} does not match {branch!r}')
    if run.get('event') not in allowed_events:
        raise AttestationError(
            f'CI run event {run.get("event")!r} is not in allowed events {sorted(allowed_events)}'
        )
    if run.get('status') != 'completed' or run.get('conclusion') != 'success':
        raise AttestationError(
            f'CI run {run.get("id")} is not a passing completed run '
            f'(status={run.get("status")!r}, conclusion={run.get("conclusion")!r})'
        )
    if workflow_path and run.get('path') != workflow_path:
        raise AttestationError(
            f'CI run workflow path {run.get("path")!r} does not match {workflow_path!r}'
        )
    return run


def github_get(api_url, repository, token, endpoint):
    url = f'{api_url.rstrip("/")}/repos/{repository}/{endpoint.lstrip("/")}'
    req = urllib.request.Request(
        url,
        headers={
            'Accept': 'application/vnd.github+json',
            'Authorization': f'Bearer {token}',
            'X-GitHub-Api-Version': '2022-11-28',
            'User-Agent': 'h6opc-attest-main-ci',
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode('utf-8'))
    except urllib.error.HTTPError as exc:
        raise AttestationError(f'GitHub API GET {endpoint} failed with HTTP {exc.code}') from exc
    except urllib.error.URLError as exc:
        raise AttestationError(f'GitHub API GET {endpoint} failed: {exc.reason}') from exc


def read_git_head():
    proc = subprocess.run(
        ['git', 'rev-parse', 'HEAD'],
        check=False,
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise AttestationError(f'git rev-parse HEAD failed: {proc.stderr.strip()}')
    return validate_sha(proc.stdout.strip(), 'git HEAD')


def evaluate_attestation(
    *,
    release_sha,
    repo_id,
    branch,
    workflow_path,
    allowed_events,
    ci_run_id,
    require_branch_head,
    fail_on_superseded,
    verify_git_head,
    fetch_json,
    get_git_head=read_git_head,
):
    sha = validate_sha(release_sha, 'release-sha')
    if not BRANCH_RE.fullmatch(branch) or '..' in branch or branch.startswith('/'):
        raise AttestationError(f'Invalid branch name: {branch!r}')

    if verify_git_head:
        git_head = get_git_head()
        if git_head != sha:
            raise AttestationError(f'Workspace HEAD {git_head} does not match release-sha {sha}')

    if ci_run_id:
        if not re.fullmatch(r'[1-9][0-9]*', str(ci_run_id)):
            raise AttestationError(f'Invalid ci-run-id: {ci_run_id!r}')
        run_id_int = int(ci_run_id)
        run = fetch_json(f'actions/runs/{run_id_int}')
        attested_run = validate_ci_run(
            run,
            expected_sha=sha,
            expected_repo_id=repo_id,
            branch=branch,
            workflow_path=workflow_path,
            allowed_events=allowed_events,
            expected_run_id=run_id_int,
        )
    else:
        query = urllib.parse.urlencode({
            'head_sha': sha,
            'branch': branch,
            'status': 'completed',
            'per_page': '50',
        })
        payload = fetch_json(f'actions/runs?{query}')
        runs = payload.get('workflow_runs') if isinstance(payload, dict) else None
        if not isinstance(runs, list):
            raise AttestationError('Unexpected response when listing workflow runs.')
        attested_run = None
        for candidate in runs:
            try:
                attested_run = validate_ci_run(
                    candidate,
                    expected_sha=sha,
                    expected_repo_id=repo_id,
                    branch=branch,
                    workflow_path=workflow_path,
                    allowed_events=allowed_events,
                )
                break
            except AttestationError:
                continue
        if attested_run is None:
            raise AttestationError(
                f'No passing completed CI run ({workflow_path or "any workflow"}) found '
                f'for {branch}@{sha} from events {sorted(allowed_events)}'
            )

    ref_endpoint = f'git/ref/heads/{urllib.parse.quote(branch, safe="/")}'
    ref_data = fetch_json(ref_endpoint)
    main_head = validate_sha((ref_data.get('object') or {}).get('sha'), f'refs/heads/{branch}')

    if require_branch_head and main_head != sha:
        if fail_on_superseded:
            raise AttestationError(f'Commit {sha} was superseded by {branch} HEAD {main_head}')
        return {
            'should-release': 'false',
            'release-sha': sha,
            'main-head-sha': main_head,
            'ci-run-id': str(attested_run['id']),
            'reason': 'superseded',
        }

    return {
        'should-release': 'true',
        'release-sha': sha,
        'main-head-sha': main_head,
        'ci-run-id': str(attested_run['id']),
        'reason': 'ok',
    }


def write_outputs(outputs):
    path = os.environ.get('GITHUB_OUTPUT')
    if not path:
        return
    with open(path, 'a', encoding='utf-8') as fh:
        for key, value in outputs.items():
            fh.write(f'{key}={value}\n')


def main():
    token = os.environ.get('GH_TOKEN') or os.environ.get('GITHUB_TOKEN') or ''
    if not token:
        raise AttestationError('GH_TOKEN / github-token is required.')
    repository = os.environ.get('GITHUB_REPOSITORY') or ''
    if '/' not in repository:
        raise AttestationError('GITHUB_REPOSITORY must be set to owner/repo.')
    repo_id_raw = os.environ.get('GITHUB_REPOSITORY_ID') or ''
    if not repo_id_raw.isdigit():
        raise AttestationError('GITHUB_REPOSITORY_ID must be a numeric repository ID.')
    api_url = os.environ.get('GITHUB_API_URL') or 'https://api.github.com'

    allowed_events = {
        item.strip()
        for item in os.environ.get('ATTEST_ALLOWED_EVENTS', 'push,workflow_dispatch').split(',')
        if item.strip()
    }
    if not allowed_events:
        raise AttestationError('ATTEST_ALLOWED_EVENTS must contain at least one event name.')

    outputs = evaluate_attestation(
        release_sha=os.environ.get('ATTEST_RELEASE_SHA', ''),
        repo_id=int(repo_id_raw),
        branch=os.environ.get('ATTEST_BRANCH', 'main').strip() or 'main',
        workflow_path=os.environ.get('ATTEST_CI_WORKFLOW_PATH', '').strip(),
        allowed_events=allowed_events,
        ci_run_id=os.environ.get('ATTEST_CI_RUN_ID', '').strip(),
        require_branch_head=parse_bool(os.environ.get('ATTEST_REQUIRE_BRANCH_HEAD'), True),
        fail_on_superseded=parse_bool(os.environ.get('ATTEST_FAIL_ON_SUPERSEDED'), False),
        verify_git_head=parse_bool(os.environ.get('ATTEST_VERIFY_GIT_HEAD'), True),
        fetch_json=lambda endpoint: github_get(api_url, repository, token, endpoint),
    )
    write_outputs(outputs)
    if outputs['should-release'] == 'true':
        print(
            f'Attested {outputs["release-sha"]} on branch HEAD '
            f'with passing CI run {outputs["ci-run-id"]}.'
        )
    else:
        print(
            f'Skipping superseded commit {outputs["release-sha"]}; '
            f'branch HEAD is now {outputs["main-head-sha"]}.'
        )


if __name__ == '__main__':
    try:
        main()
    except AttestationError as err:
        print(f'::error title=Release attestation failed::{err}', file=sys.stderr)
        sys.exit(1)
