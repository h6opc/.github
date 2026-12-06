import argparse
import base64
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import state_branch as sb  # noqa: E402

CANONICAL_RECIPIENT = 'age1en6t9q8hypafh5qfkf5m47z45rtcm9h2j2jntfamgtuusxpy93mskhpgq6'
OTHER_RECIPIENT = 'age1tfep5a4hyypean47pznwlk2kphf0c4qns67gve2pt9yflq40pfns8xassa'
SHA_A = 'a' * 40
SHA_B = 'b' * 40
SHA_TREE_1 = '1' * 40
SHA_TREE_2 = '2' * 40


def make_fake_envelope(recipient=CANONICAL_RECIPIENT, *, extra_top_key=None, kms=None, version='3.13.3'):
    enc = 'ENC[AES256_GCM,data:YWJjZA==,iv:MTIzNDU2Nzg5MDEy,tag:cXdlcnR5dWlvcGFzZGZnaA==,type:str]'
    armor = '-----BEGIN AGE ENCRYPTED FILE-----\nYWdlLWVuY3J5cHRpb24ub3JnL3Yx\n-----END AGE ENCRYPTED FILE-----\n'
    doc = {
        'data': enc,
        'sops': {
            'age': [{'recipient': recipient, 'enc': armor}],
            'lastmodified': '2026-12-05T03:00:00Z',
            'mac': enc,
            'unencrypted_suffix': '_unencrypted',
            'version': version,
        },
    }
    if kms is not None:
        doc['sops']['kms'] = kms
    if extra_top_key is not None:
        doc[extra_top_key] = 'plaintext-leak'
    return (json.dumps(doc, indent=2) + '\n').encode('utf-8')


class FakeGitHubClient:
    def __init__(self, *, head=SHA_A, parent_tree=SHA_TREE_1, new_tree=SHA_TREE_2, files=None):
        self.head = head
        self.parent_tree = parent_tree
        self.new_tree = new_tree
        self.files = dict(files or {})
        self.created_blobs = []
        self.created_trees = []
        self.created_commits = []
        self.created_refs = []
        self.updated_refs = []

    def get_branch_head(self, branch):
        return self.head

    def get_commit_tree(self, commit_sha):
        return self.parent_tree

    def get_file_raw(self, path, ref):
        return self.files.get(path)

    def create_blob(self, content_bytes):
        sha = sb.sha256_hex(content_bytes)[:40]
        self.created_blobs.append((sha, content_bytes))
        return sha

    def create_tree(self, entries, *, base_tree=None):
        self.created_trees.append((base_tree, entries))
        return self.new_tree

    def create_commit(self, message, tree_sha, parents):
        self.created_commits.append((message, tree_sha, parents))
        return SHA_B

    def create_branch_ref(self, branch, commit_sha):
        self.created_refs.append((branch, commit_sha))
        self.head = commit_sha

    def update_branch_ref_cas(self, branch, commit_sha):
        self.updated_refs.append((branch, commit_sha))
        self.head = commit_sha


class StateBranchTests(unittest.TestCase):
    def test_validate_sops_binary_envelope_accepts_canonical_envelope(self):
        raw = make_fake_envelope()
        doc = sb.validate_sops_binary_envelope(raw, [CANONICAL_RECIPIENT])
        self.assertEqual(set(doc.keys()), {'data', 'sops'})

    def test_validate_sops_binary_envelope_rejects_plaintext_or_wrong_recipient(self):
        with self.assertRaises(sb.StateBranchError):
            sb.validate_sops_binary_envelope(make_fake_envelope(extra_top_key='resources'), [CANONICAL_RECIPIENT])
        with self.assertRaises(sb.StateBranchError):
            sb.validate_sops_binary_envelope(make_fake_envelope(recipient=OTHER_RECIPIENT), [CANONICAL_RECIPIENT])
        with self.assertRaises(sb.StateBranchError):
            sb.validate_sops_binary_envelope(make_fake_envelope(kms=[{'arn': 'arn:aws:kms:...'}]), [CANONICAL_RECIPIENT])
        dup_json = b'{"data":"x","data":"y","sops":{}}'
        with self.assertRaises(sb.StateBranchError):
            sb.validate_sops_binary_envelope(dup_json, [CANONICAL_RECIPIENT])

    def test_parse_mappings_and_path_safety(self):
        self.assertEqual(
            sb.parse_mappings('terraform/infra/volcengine=volcengine, .'),
            [('terraform/infra/volcengine', 'volcengine'), ('.', '.')],
        )
        self.assertEqual(sb.branch_state_path('.'), 'terraform.tfstate.sops')
        self.assertEqual(sb.branch_state_path('volcengine'), 'volcengine/terraform.tfstate.sops')
        with self.assertRaises(sb.StateBranchError):
            sb.parse_mappings('../escape')
        with self.assertRaises(sb.StateBranchError):
            sb.parse_mappings('/abs/path')
        with self.assertRaises(sb.StateBranchError):
            sb.validate_branch('terraform-state/../main')

    def test_commit_rejects_sops_age_key_in_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            old = os.environ.get('SOPS_AGE_KEY')
            os.environ['SOPS_AGE_KEY'] = 'dummy-nonempty-for-test'
            try:
                args = argparse.Namespace(
                    bundle=tmp,
                    repo='h6opc/infra',
                    branch='terraform-state',
                    recipients=CANONICAL_RECIPIENT,
                )
                with self.assertRaises(sb.StateBranchError):
                    sb.cmd_commit(args, client=FakeGitHubClient())
            finally:
                if old is None:
                    os.environ.pop('SOPS_AGE_KEY', None)
                else:
                    os.environ['SOPS_AGE_KEY'] = old

    def test_commit_cas_update_preserves_base_tree_and_validates_bundle(self):
        with tempfile.TemporaryDirectory() as tmp:
            bundle = Path(tmp) / 'bundle'
            (bundle / 'volcengine').mkdir(parents=True)
            sealed = make_fake_envelope()
            (bundle / 'volcengine' / 'terraform.tfstate.sops').write_bytes(sealed)
            req = {
                'schema': 1,
                'repository': 'h6opc/infra',
                'branch': 'terraform-state',
                'parent': SHA_A,
                'recipients': [CANONICAL_RECIPIENT],
                'files': {'volcengine/terraform.tfstate.sops': sb.sha256_hex(sealed)},
                'commit_message': 'Checkpoint volcengine state',
            }
            (bundle / sb.REQUEST_FILE).write_text(json.dumps(req), encoding='utf-8')
            # Optional before-apply directory must be ignored during commit.
            (bundle / sb.BEFORE_APPLY_DIR / 'volcengine').mkdir(parents=True)
            (bundle / sb.BEFORE_APPLY_DIR / 'volcengine' / 'terraform.tfstate.sops').write_bytes(sealed)

            saved = os.environ.pop('SOPS_AGE_KEY', None)
            try:
                client = FakeGitHubClient(head=SHA_A, parent_tree=SHA_TREE_1, new_tree=SHA_TREE_2)
                result = sb.cmd_commit(
                    argparse.Namespace(
                        bundle=str(bundle),
                        repo='h6opc/infra',
                        branch='terraform-state',
                        recipients=CANONICAL_RECIPIENT,
                    ),
                    client=client,
                )
                self.assertEqual(result, {'commit_sha': SHA_B, 'changed': True})
                self.assertEqual(client.created_trees[0][0], SHA_TREE_1)
                self.assertEqual(client.created_commits[0][2], [SHA_A])
                self.assertEqual(client.updated_refs, [('terraform-state', SHA_B)])
            finally:
                if saved is not None:
                    os.environ['SOPS_AGE_KEY'] = saved

    def test_commit_skips_noop_tree_and_rejects_cas_conflict_or_extra_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            bundle = Path(tmp) / 'bundle'
            bundle.mkdir()
            sealed = make_fake_envelope()
            (bundle / 'terraform.tfstate.sops').write_bytes(sealed)
            req = {
                'schema': 1,
                'repository': 'h6opc/forge',
                'branch': 'terraform-state',
                'parent': SHA_A,
                'recipients': [CANONICAL_RECIPIENT],
                'files': {'terraform.tfstate.sops': sb.sha256_hex(sealed)},
                'commit_message': 'Checkpoint forge',
            }
            (bundle / sb.REQUEST_FILE).write_text(json.dumps(req), encoding='utf-8')

            saved = os.environ.pop('SOPS_AGE_KEY', None)
            try:
                # 1. No-op tree skips commit cleanly.
                noop_client = FakeGitHubClient(head=SHA_A, parent_tree=SHA_TREE_1, new_tree=SHA_TREE_1)
                res = sb.cmd_commit(
                    argparse.Namespace(
                        bundle=str(bundle),
                        repo='h6opc/forge',
                        branch='terraform-state',
                        recipients=CANONICAL_RECIPIENT,
                    ),
                    client=noop_client,
                )
                self.assertEqual(res, {'commit_sha': SHA_A, 'changed': False})
                self.assertEqual(noop_client.created_commits, [])

                # 2. CAS conflict when live HEAD moved.
                conflict_client = FakeGitHubClient(head=SHA_B)
                with self.assertRaises(sb.StateBranchError):
                    sb.cmd_commit(
                        argparse.Namespace(
                            bundle=str(bundle),
                            repo='h6opc/forge',
                            branch='terraform-state',
                            recipients=CANONICAL_RECIPIENT,
                        ),
                        client=conflict_client,
                    )

                # 3. Extra unmanifested file in bundle is rejected.
                (bundle / 'rogue.txt').write_text('nope', encoding='utf-8')
                with self.assertRaises(sb.StateBranchError):
                    sb.cmd_commit(
                        argparse.Namespace(
                            bundle=str(bundle),
                            repo='h6opc/forge',
                            branch='terraform-state',
                            recipients=CANONICAL_RECIPIENT,
                        ),
                        client=FakeGitHubClient(head=SHA_A),
                    )
            finally:
                if saved is not None:
                    os.environ['SOPS_AGE_KEY'] = saved

    def test_commit_orphan_bootstrap_creates_root_commit_and_ref(self):
        with tempfile.TemporaryDirectory() as tmp:
            bundle = Path(tmp) / 'bundle'
            bundle.mkdir()
            sealed = make_fake_envelope()
            (bundle / 'terraform.tfstate.sops').write_bytes(sealed)
            req = {
                'schema': 1,
                'repository': 'h6opc/forge',
                'branch': 'terraform-state',
                'parent': None,
                'recipients': [CANONICAL_RECIPIENT],
                'files': {'terraform.tfstate.sops': sb.sha256_hex(sealed)},
                'commit_message': 'Initialize Terraform state',
            }
            (bundle / sb.REQUEST_FILE).write_text(json.dumps(req), encoding='utf-8')

            saved = os.environ.pop('SOPS_AGE_KEY', None)
            try:
                client = FakeGitHubClient(head=None, parent_tree=None, new_tree=SHA_TREE_2)
                res = sb.cmd_commit(
                    argparse.Namespace(
                        bundle=str(bundle),
                        repo='h6opc/forge',
                        branch='terraform-state',
                        recipients=CANONICAL_RECIPIENT,
                    ),
                    client=client,
                )
                self.assertEqual(res, {'commit_sha': SHA_B, 'changed': True})
                self.assertIsNone(client.created_trees[0][0])
                self.assertEqual(client.created_commits[0][2], [])
                self.assertEqual(client.created_refs, [('terraform-state', SHA_B)])
            finally:
                if saved is not None:
                    os.environ['SOPS_AGE_KEY'] = saved

    def test_sops_encrypt_binary_isolates_config_and_cwd(self):
        captured = {}

        class FakeProc:
            returncode = 0
            stdout = make_fake_envelope()
            stderr = b''

        def fake_run(cmd, *, cwd=None, env=None, capture_output=False, check=False):
            captured['cmd'] = cmd
            captured['cwd'] = cwd
            captured['env'] = env
            return FakeProc()

        orig_run = sb.subprocess.run
        sb.subprocess.run = fake_run
        try:
            out = sb.sops_encrypt_binary(b'{"version":4}\n', [CANONICAL_RECIPIENT], sops_bin='/usr/bin/sops')
        finally:
            sb.subprocess.run = orig_run

        self.assertEqual(out, make_fake_envelope())
        self.assertEqual(captured['cmd'][:4], ['/usr/bin/sops', '--config', os.devnull, 'encrypt'])
        self.assertEqual(captured['cwd'], os.path.dirname(captured['cmd'][-1]))
        self.assertNotIn('SOPS_AGE_KEY', captured['env'])
        self.assertNotIn('GH_TOKEN', captured['env'])


if __name__ == '__main__':
    unittest.main()
