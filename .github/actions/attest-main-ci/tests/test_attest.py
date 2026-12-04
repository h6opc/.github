import importlib.util
from pathlib import Path
import unittest

MODULE_PATH = Path(__file__).resolve().parents[1] / 'attest.py'
SPEC = importlib.util.spec_from_file_location('h6opc_attest', MODULE_PATH)
attest = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(attest)


SHA_A = 'a' * 40
SHA_B = 'b' * 40


def make_run(**overrides):
    base = {
        'id': 1001,
        'path': '.github/workflows/ci.yml',
        'event': 'push',
        'head_branch': 'main',
        'status': 'completed',
        'conclusion': 'success',
        'head_sha': SHA_A,
        'repository': {'id': 999},
        'head_repository': {'id': 999},
    }
    base.update(overrides)
    return base


class AttestMainCiTests(unittest.TestCase):
    def test_valid_explicit_run_id_passes(self):
        def fetch(endpoint):
            if endpoint == 'actions/runs/1001':
                return make_run()
            if endpoint == 'git/ref/heads/main':
                return {'object': {'sha': SHA_A}}
            raise AssertionError(f'Unexpected endpoint: {endpoint}')

        out = attest.evaluate_attestation(
            release_sha=SHA_A,
            repo_id=999,
            branch='main',
            workflow_path='.github/workflows/ci.yml',
            allowed_events={'push', 'workflow_dispatch'},
            ci_run_id='1001',
            require_branch_head=True,
            fail_on_superseded=False,
            verify_git_head=True,
            fetch_json=fetch,
            get_git_head=lambda: SHA_A,
        )
        self.assertEqual(out['should-release'], 'true')
        self.assertEqual(out['ci-run-id'], '1001')
        self.assertEqual(out['reason'], 'ok')

    def test_lookup_without_run_id_finds_passing_ci_run(self):
        def fetch(endpoint):
            if endpoint.startswith('actions/runs?'):
                return {
                    'workflow_runs': [
                        make_run(id=998, path='.github/workflows/codex-review.yml'),
                        make_run(id=999, conclusion='failure'),
                        make_run(id=1002, event='workflow_dispatch'),
                    ]
                }
            if endpoint == 'git/ref/heads/main':
                return {'object': {'sha': SHA_A}}
            raise AssertionError(f'Unexpected endpoint: {endpoint}')

        out = attest.evaluate_attestation(
            release_sha=SHA_A,
            repo_id=999,
            branch='main',
            workflow_path='.github/workflows/ci.yml',
            allowed_events={'push', 'workflow_dispatch'},
            ci_run_id='',
            require_branch_head=True,
            fail_on_superseded=False,
            verify_git_head=True,
            fetch_json=fetch,
            get_git_head=lambda: SHA_A,
        )
        self.assertEqual(out['should-release'], 'true')
        self.assertEqual(out['ci-run-id'], '1002')

    def test_superseded_branch_head_skips_or_fails_per_flag(self):
        def fetch(endpoint):
            if endpoint == 'actions/runs/1001':
                return make_run()
            if endpoint == 'git/ref/heads/main':
                return {'object': {'sha': SHA_B}}
            raise AssertionError(f'Unexpected endpoint: {endpoint}')

        skipped = attest.evaluate_attestation(
            release_sha=SHA_A,
            repo_id=999,
            branch='main',
            workflow_path='.github/workflows/ci.yml',
            allowed_events={'push'},
            ci_run_id='1001',
            require_branch_head=True,
            fail_on_superseded=False,
            verify_git_head=True,
            fetch_json=fetch,
            get_git_head=lambda: SHA_A,
        )
        self.assertEqual(skipped['should-release'], 'false')
        self.assertEqual(skipped['reason'], 'superseded')
        self.assertEqual(skipped['main-head-sha'], SHA_B)

        with self.assertRaises(attest.AttestationError):
            attest.evaluate_attestation(
                release_sha=SHA_A,
                repo_id=999,
                branch='main',
                workflow_path='.github/workflows/ci.yml',
                allowed_events={'push'},
                ci_run_id='1001',
                require_branch_head=True,
                fail_on_superseded=True,
                verify_git_head=True,
                fetch_json=fetch,
                get_git_head=lambda: SHA_A,
            )

    def test_rejects_fork_repo_wrong_event_and_git_head_mismatch(self):
        with self.assertRaises(attest.AttestationError):
            attest.validate_ci_run(
                make_run(head_repository={'id': 12345}),
                expected_sha=SHA_A,
                expected_repo_id=999,
                branch='main',
                workflow_path='.github/workflows/ci.yml',
                allowed_events={'push'},
            )

        with self.assertRaises(attest.AttestationError):
            attest.validate_ci_run(
                make_run(event='pull_request'),
                expected_sha=SHA_A,
                expected_repo_id=999,
                branch='main',
                workflow_path='.github/workflows/ci.yml',
                allowed_events={'push'},
            )

        with self.assertRaises(attest.AttestationError):
            attest.evaluate_attestation(
                release_sha=SHA_A,
                repo_id=999,
                branch='main',
                workflow_path='.github/workflows/ci.yml',
                allowed_events={'push'},
                ci_run_id='1001',
                require_branch_head=True,
                fail_on_superseded=False,
                verify_git_head=True,
                fetch_json=lambda _: make_run(),
                get_git_head=lambda: SHA_B,
            )


if __name__ == '__main__':
    unittest.main()
