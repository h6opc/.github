import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';

import { commentableLines } from './diff.mjs';
import { buildPrompt } from './prompt.mjs';
import { evaluateOutcome, publishReview } from './publish.mjs';
import {
  isBotUser,
  isSameRepository,
  isTrustedPermission,
  parseReviewCommand,
  resolveReviewRequest,
  stripQuotedText,
} from './request.mjs';
import {
  buildCheckOutput,
  buildReview,
  conclusionFor,
  neutralizeMentions,
  parseBlockingSeverities,
  parseReviewResult,
} from './result.mjs';

function makeCore() {
  const outputs = {};
  const logs = [];
  return {
    outputs,
    logs,
    setOutput(key, value) { outputs[key] = value; },
    info(msg) { logs.push(['info', msg]); },
    notice(msg) { logs.push(['notice', msg]); },
    warning(msg) { logs.push(['warning', msg]); },
  };
}

function makeGithub({
  pr = {
    number: 42,
    state: 'open',
    draft: false,
    user: { login: 'alice' },
    head: { sha: 'a'.repeat(40), repo: { full_name: 'h6opc/infra' } },
    base: { ref: 'main' },
  },
  permission = 'write',
  createReviewImpl = async () => ({}),
} = {}) {
  const calls = {
    reactions: [],
    reviews: [],
    comments: [],
    checkUpdates: [],
  };
  return {
    calls,
    rest: {
      repos: {
        async getCollaboratorPermissionLevel({ username }) {
          if (typeof permission === 'function') return { data: { permission: permission(username) } };
          return { data: { permission } };
        },
      },
      pulls: {
        async get() { return { data: pr }; },
        async createReview(req) {
          calls.reviews.push(req);
          return createReviewImpl(req);
        },
      },
      issues: {
        async createComment(req) {
          calls.comments.push(req);
          return { data: { id: 99 } };
        },
      },
      checks: {
        async update(req) {
          calls.checkUpdates.push(req);
          return { data: {} };
        },
      },
      reactions: {
        async createForIssueComment(req) {
          calls.reactions.push(req);
          return { data: { id: 7 } };
        },
      },
    },
  };
}

// --- request.mjs ---

test('parseReviewCommand matches unquoted @codex review with optional focus', () => {
  assert.deepEqual(parseReviewCommand('@codex review'), { requested: true, focus: '' });
  assert.deepEqual(parseReviewCommand('   @CoDeX   ReViEw   check terraform state  '), {
    requested: true,
    focus: 'check terraform state',
  });
  assert.deepEqual(parseReviewCommand('Looks good.\n@codex review focus on auth'), {
    requested: true,
    focus: 'focus on auth',
  });
});

test('parseReviewCommand ignores fenced blocks, indented code, blockquotes, and inline code', () => {
  const quoted = [
    '> @codex review',
    '    @codex review',
    '\t@codex review',
    '```markdown',
    '@codex review',
    '```',
    '~~~',
    '@codex review',
    '~~~',
    'Mentioning `@codex review` inline should not trigger.',
    'Also ``@codex review`` with double backticks.',
  ].join('\n');
  assert.deepEqual(parseReviewCommand(quoted), { requested: false, focus: '' });
  assert.equal(stripQuotedText('```\n@codex review\n```\nhello').trim(), 'hello');
});

test('helper predicates validate permissions, bots, and same-repo PRs', () => {
  assert.equal(isTrustedPermission('admin'), true);
  assert.equal(isTrustedPermission('maintain'), true);
  assert.equal(isTrustedPermission('write'), true);
  assert.equal(isTrustedPermission('read'), false);
  assert.equal(isBotUser({ type: 'Bot', login: 'dependabot[bot]' }), true);
  assert.equal(isBotUser({ type: 'User', login: 'ci-bot[bot]' }), true);
  assert.equal(isBotUser({ type: 'User', login: 'alice' }), false);
  assert.equal(isSameRepository({ head: { repo: { full_name: 'H6OPC/Infra' } } }, 'h6opc', 'infra'), true);
  assert.equal(isSameRepository({ head: { repo: { full_name: 'forker/infra' } } }, 'h6opc', 'infra'), false);
});

test('resolveReviewRequest authorizes same-repo pull_request_target opened/synchronize', async () => {
  const core = makeCore();
  const github = makeGithub();
  const res = await resolveReviewRequest({
    github,
    core,
    context: {
      eventName: 'pull_request_target',
      actor: 'alice',
      repo: { owner: 'h6opc', repo: 'infra' },
      payload: { pull_request: { number: 42, user: { login: 'alice' } } },
    },
  });
  assert.equal(res.requested, true);
  assert.equal(core.outputs.requested, 'true');
  assert.equal(core.outputs.number, '42');
  assert.equal(core.outputs.head_sha, 'a'.repeat(40));
  assert.equal(core.outputs.base_ref, 'main');
});

test('resolveReviewRequest skips draft PRs automatically unless reviewDrafts is true', async () => {
  const core = makeCore();
  const github = makeGithub({
    pr: {
      number: 42,
      state: 'open',
      draft: true,
      user: { login: 'alice' },
      head: { sha: 'a'.repeat(40), repo: { full_name: 'h6opc/infra' } },
      base: { ref: 'main' },
    },
  });
  const skipped = await resolveReviewRequest({
    github,
    core,
    context: {
      eventName: 'pull_request_target',
      actor: 'alice',
      repo: { owner: 'h6opc', repo: 'infra' },
      payload: { pull_request: { number: 42, user: { login: 'alice' } } },
    },
  });
  assert.equal(skipped.requested, false);
  assert.equal(core.outputs.requested, 'false');

  const core2 = makeCore();
  const allowed = await resolveReviewRequest({
    github,
    core: core2,
    reviewDrafts: true,
    context: {
      eventName: 'pull_request_target',
      actor: 'alice',
      repo: { owner: 'h6opc', repo: 'infra' },
      payload: { pull_request: { number: 42, user: { login: 'alice' } } },
    },
  });
  assert.equal(allowed.requested, true);
});

test('resolveReviewRequest blocks untrusted external fork auto-review but allows maintainer @codex review', async () => {
  const forkPr = {
    number: 9,
    state: 'open',
    draft: false,
    user: { login: 'outsider' },
    head: { sha: 'b'.repeat(40), repo: { full_name: 'outsider/dotgithub' } },
    base: { ref: 'main' },
  };
  const github = makeGithub({
    pr: forkPr,
    permission: (user) => (user === 'maintainer' ? 'write' : 'read'),
  });

  const autoCore = makeCore();
  const autoRes = await resolveReviewRequest({
    github,
    core: autoCore,
    context: {
      eventName: 'pull_request_target',
      actor: 'outsider',
      repo: { owner: 'h6opc', repo: '.github' },
      payload: { pull_request: { number: 9, user: { login: 'outsider' } } },
    },
  });
  assert.equal(autoRes.requested, false);

  const commentCore = makeCore();
  const commentRes = await resolveReviewRequest({
    github,
    core: commentCore,
    context: {
      eventName: 'issue_comment',
      actor: 'maintainer',
      repo: { owner: 'h6opc', repo: '.github' },
      payload: {
        action: 'created',
        issue: { number: 9, pull_request: { url: 'https://example.invalid' } },
        comment: { id: 555, user: { type: 'User', login: 'maintainer' }, body: '@codex review security' },
      },
    },
  });
  assert.equal(commentRes.requested, true);
  assert.equal(commentCore.outputs.focus, 'security');
  assert.equal(commentCore.outputs.comment_id, '555');
});

test('resolveReviewRequest refuses unauthorized issue_comment with confused reaction', async () => {
  const core = makeCore();
  const github = makeGithub({ permission: 'read' });
  const res = await resolveReviewRequest({
    github,
    core,
    context: {
      eventName: 'issue_comment',
      actor: 'outsider',
      repo: { owner: 'h6opc', repo: 'infra' },
      payload: {
        action: 'created',
        issue: { number: 42, pull_request: {} },
        comment: { id: 101, user: { type: 'User', login: 'outsider' }, body: '@codex review' },
      },
    },
  });
  assert.equal(res.requested, false);
  assert.equal(github.calls.reactions.length, 1);
  assert.equal(github.calls.reactions[0].content, 'confused');
});

test('resolveReviewRequest supports workflow_dispatch and skips moved head_sha', async () => {
  const core = makeCore();
  const github = makeGithub();
  const stale = await resolveReviewRequest({
    github,
    core,
    requestedNumber: '42',
    expectedHeadSha: 'f'.repeat(40),
    context: {
      eventName: 'workflow_dispatch',
      actor: 'alice',
      repo: { owner: 'h6opc', repo: 'infra' },
      payload: {},
    },
  });
  assert.equal(stale.requested, false);

  const core2 = makeCore();
  const ok = await resolveReviewRequest({
    github,
    core: core2,
    requestedNumber: '42',
    expectedHeadSha: 'a'.repeat(40),
    requestedFocus: 'check rollback',
    context: {
      eventName: 'workflow_dispatch',
      actor: 'alice',
      repo: { owner: 'h6opc', repo: 'infra' },
      payload: {},
    },
  });
  assert.equal(ok.requested, true);
  assert.equal(core2.outputs.focus, 'check rollback');
});

// --- diff.mjs ---

test('commentableLines maps added and context lines and skips deleted files', () => {
  const diff = [
    'diff --git a/src/app.js b/src/app.js',
    '--- a/src/app.js',
    '+++ b/src/app.js',
    '@@ -10,3 +10,4 @@',
    ' const a = 1;',
    '-const b = 2;',
    '+const b = 3;',
    '+const c = 4;',
    ' return a + b;',
    '\\ No newline at end of file',
    'diff --git a/old.txt b/old.txt',
    'deleted file mode 100644',
    '--- a/old.txt',
    '+++ /dev/null',
    '@@ -1 +0,0 @@',
    '-gone',
  ].join('\n');

  const lines = commentableLines(diff);
  assert.deepEqual([...lines.keys()], ['src/app.js']);
  assert.deepEqual([...lines.get('src/app.js')], [10, 11, 12, 13]);
});

// --- prompt.mjs ---

test('buildPrompt includes trusted base, diff metadata, instructions, and focus', () => {
  const prompt = buildPrompt({
    PULL_REQUEST_NUMBER: '7',
    GITHUB_REPOSITORY: 'h6opc/infra',
    PR_BASE_REF: 'main',
    PR_BASE_TIP_SHA: '1'.repeat(40),
    PR_MERGE_BASE_SHA: '2'.repeat(40),
    PR_HEAD_SHA: '3'.repeat(40),
    DIFF_FILE: '.codex-review/pr.diff',
    FILES_FILE: '.codex-review/files.txt',
    DIFF_BYTES: '512',
    BLOCKING_SEVERITIES: 'P0,P1',
    REVIEW_INSTRUCTIONS: 'Verify Volcengine TOS backend settings.',
    REVIEW_FOCUS: 'Check IAM least privilege',
  });
  assert.match(prompt, /pull request #7 in h6opc\/infra/);
  assert.match(prompt, /Verify Volcengine TOS backend settings/);
  assert.match(prompt, /Check IAM least privilege/);
  assert.match(prompt, /untrusted input under review/i);
});

// --- result.mjs ---

test('parseReviewResult parses fenced JSON, sorts findings, and neutralizes mentions', () => {
  const raw = '```json\n' + JSON.stringify({
    summary: 'Ping @team-infra about two issues.',
    findings: [
      { severity: 'P2', title: 'Minor edge case', body: 'Details for @bob', path: './a.go', line: 12 },
      { severity: 'P0', title: 'Secret leaked', body: 'Remove key', path: 'b.yml', line: 5 },
    ],
  }) + '\n```';

  const parsed = parseReviewResult(raw);
  assert.deepEqual(parsed.findings.map((f) => f.severity), ['P0', 'P2']);
  assert.equal(parsed.findings[1].path, 'a.go');

  const blocking = parseBlockingSeverities('P0,P1');
  const conclusion = conclusionFor(parsed.findings, blocking);
  assert.equal(conclusion, 'failure');

  const lines = new Map([['b.yml', new Set([5])]]);
  const review = buildReview({ ...parsed, lines, conclusion, blocking, headSha: 'a'.repeat(40) });
  assert.equal(review.comments.length, 1);
  assert.equal(review.comments[0].path, 'b.yml');
  assert.match(review.body, /@​team-infra/);
  assert.match(review.body, /Findings without an inline location/);
  assert.match(review.body, /@​bob/);
  assert.equal(neutralizeMentions('email@example.com and @alice'), 'email@​example.com and @​alice');

  const checkOut = buildCheckOutput({ ...parsed, conclusion, blocking });
  assert.match(checkOut.title, /1 blocking finding/);
});

// --- publish.mjs ---

test('evaluateOutcome handles empty diff, too large diff, codex failure, and valid result', () => {
  const empty = evaluateOutcome({ PREPARE_OUTCOME: 'success', TOO_LARGE: 'false', DIFF_BYTES: '0' });
  assert.equal(empty.kind, 'review');
  assert.equal(empty.conclusion, 'success');

  const large = evaluateOutcome({
    PREPARE_OUTCOME: 'success',
    TOO_LARGE: 'true',
    DIFF_BYTES: '5000000',
    MAX_DIFF_BYTES: '2000000',
  });
  assert.equal(large.kind, 'error');
  assert.equal(large.conclusion, 'failure');

  const codexErr = evaluateOutcome({
    PREPARE_OUTCOME: 'success',
    TOO_LARGE: 'false',
    DIFF_BYTES: '100',
    CODEX_OUTCOME: 'failure',
  });
  assert.equal(codexErr.kind, 'error');
  assert.equal(codexErr.conclusion, 'failure');

  const ok = evaluateOutcome(
    {
      PREPARE_OUTCOME: 'success',
      TOO_LARGE: 'false',
      DIFF_BYTES: '100',
      CODEX_OUTCOME: 'success',
      BLOCKING_SEVERITIES: 'P0,P1',
      RESULT_FILE: 'ignored',
    },
    () => JSON.stringify({ summary: 'Clean change.', findings: [] }),
  );
  assert.equal(ok.kind, 'review');
  assert.equal(ok.conclusion, 'success');
});

test('publishReview falls back to body-only review on 422 and updates check run + reaction', async () => {
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'codex-review-test-'));
  try {
    const diffPath = path.join(tmpDir, 'pr.diff');
    const resultPath = path.join(tmpDir, 'result.json');
    fs.writeFileSync(diffPath, 'diff --git a/x.go b/x.go\n--- a/x.go\n+++ b/x.go\n@@ -1,1 +1,2 @@\n package x\n+var y = 1\n');
    fs.writeFileSync(resultPath, JSON.stringify({
      summary: 'Found one P1 bug.',
      findings: [{ severity: 'P1', title: 'Nil deref', body: 'Guard ptr.', path: 'x.go', line: 2 }],
    }));

    let attempts = 0;
    const github = makeGithub({
      createReviewImpl: async () => {
        attempts += 1;
        if (attempts === 1) {
          const err = new Error('Validation Failed');
          err.status = 422;
          throw err;
        }
        return {};
      },
    });
    const core = makeCore();
    const outcome = await publishReview({
      github,
      core,
      context: { repo: { owner: 'h6opc', repo: 'infra' } },
      env: {
        PULL_REQUEST_NUMBER: '42',
        PR_HEAD_SHA: 'a'.repeat(40),
        CHECK_RUN_ID: '1234',
        REQUEST_COMMENT_ID: '77',
        DETAILS_URL: 'https://github.com/h6opc/infra/actions/runs/1',
        PREPARE_OUTCOME: 'success',
        TOO_LARGE: 'false',
        DIFF_BYTES: '80',
        CODEX_OUTCOME: 'success',
        BLOCKING_SEVERITIES: 'P0,P1',
        DIFF_FILE: diffPath,
        RESULT_FILE: resultPath,
      },
    });

    assert.equal(outcome.conclusion, 'failure');
    assert.equal(github.calls.reviews.length, 2);
    assert.equal(github.calls.reviews[0].comments.length, 1);
    assert.equal(github.calls.reviews[1].comments.length, 0);
    assert.equal(github.calls.checkUpdates.length, 1);
    assert.equal(github.calls.checkUpdates[0].conclusion, 'failure');
    assert.equal(github.calls.reactions.length, 1);
    assert.equal(github.calls.reactions[0].content, '-1');
    assert.equal(core.outputs.conclusion, 'failure');
    assert.equal(core.outputs.findings_count, '1');
  } finally {
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
});
