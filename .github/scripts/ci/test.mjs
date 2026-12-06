import assert from 'node:assert/strict';
import test from 'node:test';

import {
  checkCheckoutPersistCredentials,
  checkCompositeActionOutputs,
  checkSecretLeaks,
  checkUsesPinning,
} from './validate-repo.mjs';

test('checkUsesPinning accepts full 40-char SHAs, local actions, and internal tags in templates only', () => {
  const sha = 'a'.repeat(40);
  assert.deepEqual(
    checkUsesPinning(`- uses: actions/checkout@${sha} # v7\n- uses: ./.github/workflows/codex-review.yml\n`, 'a.yml'),
    [],
  );
  assert.equal(
    checkUsesPinning('- uses: actions/checkout@v4\n', 'a.yml').length,
    1,
  );
  assert.equal(
    checkUsesPinning('uses: h6opc/.github/.github/workflows/ci-go.yml@v1\n', 't.yml', { allowH6opcTags: true }).length,
    0,
  );
  assert.equal(
    checkUsesPinning('uses: h6opc/.github/.github/workflows/ci-go.yml@v1\n', 'w.yml', { allowH6opcTags: false }).length,
    1,
  );
});

test('checkCheckoutPersistCredentials requires persist-credentials: false on actions/checkout', () => {
  const ok = [
    'steps:',
    '  - uses: actions/checkout@' + 'a'.repeat(40),
    '    with:',
    '      persist-credentials: false',
  ].join('\n');
  assert.deepEqual(checkCheckoutPersistCredentials(ok, 'ok.yml'), []);

  const bad = [
    'steps:',
    '  - uses: actions/checkout@' + 'a'.repeat(40),
    '  - run: echo hi',
  ].join('\n');
  assert.equal(checkCheckoutPersistCredentials(bad, 'bad.yml').length, 1);
});

test('checkSecretLeaks flags PEM keys, age secret keys, and tokens', () => {
  assert.deepEqual(checkSecretLeaks('SOPS_AGE_KEY: ${{ secrets.SOPS_AGE_KEY }}', 'ok.yml'), []);
  assert.equal(checkSecretLeaks('-----BEGIN OPENSSH PRIVATE KEY-----', 'bad.txt').length, 1);
  assert.equal(checkSecretLeaks('AGE-SECRET-KEY-1ABCDEFGHIJKLMNOPQRSTUVWXYZ012345', 'bad.txt').length, 1);
  assert.equal(checkSecretLeaks('ghp_1234567890abcdefghij123456', 'bad.txt').length, 1);
});

test('checkCompositeActionOutputs rejects github.action_path under outputs but allows it in runs', () => {
  const ok = [
    'outputs:',
    '  helper-script:',
    '    value: ${{ steps.install.outputs.helper-script }}',
    'runs:',
    '  using: composite',
    '  steps:',
    '    - run: bash "${{ github.action_path }}/install.sh"',
  ].join('\n');
  assert.deepEqual(checkCompositeActionOutputs(ok, 'ok/action.yml'), []);

  const bad = [
    'outputs:',
    '  helper-script:',
    '    value: ${{ github.action_path }}/with-sops-env.sh',
    'runs:',
    '  using: composite',
  ].join('\n');
  assert.equal(checkCompositeActionOutputs(bad, 'bad/action.yml').length, 1);
});
