// Pull-request trigger resolution and `@codex review` comment parsing.

const MAX_FOCUS_LENGTH = 500;
const TRUSTED_PERMISSIONS = new Set(['admin', 'maintain', 'write']);
const HEX_SHA = /^[0-9a-f]{40}$/i;

// CommonMark treats 4+ leading spaces as an indented code block, so allow 0-3.
const REVIEW_COMMAND = /^ {0,3}@codex[ \t]+review(?:[ \t]+(.*?))?[ \t]*$/im;
const FENCE = /^ {0,3}(`{3,}|~{3,})/;
const BLOCK_QUOTE = /^ {0,3}>/;
const INDENTED_CODE = /^(?: {4}|\t)/;
const PARAGRAPH_BREAK = /\n[ \t]*\n/;

function blankRun(chunk) {
  return chunk.replace(/[^\n]/g, ' ');
}

function paragraphEnd(text, from) {
  const match = PARAGRAPH_BREAK.exec(text.slice(from));
  return match === null ? text.length : from + match.index + 1;
}

// Blank inline code spans while keeping newlines intact so surrounding lines do not merge.
function stripInlineCode(text) {
  let out = '';
  let index = 0;
  while (index < text.length) {
    if (text[index] !== '`') {
      out += text[index];
      index += 1;
      continue;
    }
    let openEnd = index;
    while (text[openEnd] === '`') openEnd += 1;
    const runLength = openEnd - index;
    const bound = paragraphEnd(text, index);
    let search = openEnd;
    let closeStart = -1;
    while (search < bound) {
      const next = text.indexOf('`', search);
      if (next === -1 || next >= bound) break;
      let closeEnd = next;
      while (text[closeEnd] === '`') closeEnd += 1;
      if (closeEnd - next === runLength) {
        closeStart = next;
        break;
      }
      search = closeEnd;
    }
    if (closeStart === -1) {
      out += text.slice(index, openEnd);
      index = openEnd;
      continue;
    }
    const spanEnd = closeStart + runLength;
    out += blankRun(text.slice(index, spanEnd));
    index = spanEnd;
  }
  return out;
}

/**
 * Strips fenced code blocks, indented code blocks, block quotes, and inline code spans
 * so quoted mentions of `@codex review` do not trigger a review.
 */
export function stripQuotedText(body) {
  const lines = String(body ?? '').split(/\r\n|\r|\n/);
  const kept = [];
  let openFence = '';
  for (const line of lines) {
    const fence = FENCE.exec(line);
    if (openFence) {
      const closes = fence
        && fence[1][0] === openFence[0]
        && fence[1].length >= openFence.length
        && line.slice(fence[0].length).trim() === '';
      if (closes) openFence = '';
      kept.push('');
      continue;
    }
    if (fence) {
      openFence = fence[1];
      kept.push('');
      continue;
    }
    if (BLOCK_QUOTE.test(line) || INDENTED_CODE.test(line)) {
      kept.push('');
      continue;
    }
    kept.push(line);
  }
  return stripInlineCode(kept.join('\n'));
}

/**
 * Parses an issue comment body for an unquoted `@codex review [optional focus]` line.
 */
export function parseReviewCommand(body) {
  const cleaned = stripQuotedText(body);
  const match = REVIEW_COMMAND.exec(cleaned);
  if (!match) {
    return { requested: false, focus: '' };
  }
  const focus = (match[1] ?? '').trim().slice(0, MAX_FOCUS_LENGTH);
  return { requested: true, focus };
}

export function isTrustedPermission(permission) {
  return TRUSTED_PERMISSIONS.has(String(permission ?? '').toLowerCase());
}

export function isSameRepository(pr, owner, repo) {
  return pr?.head?.repo?.full_name?.toLowerCase() === `${owner}/${repo}`.toLowerCase();
}

export function isBotUser(user) {
  const type = String(user?.type ?? '').toLowerCase();
  const login = String(user?.login ?? '');
  return type === 'bot' || /\[bot\]$/i.test(login);
}

async function permissionOf(github, owner, repo, username) {
  if (!username) return 'none';
  try {
    const { data } = await github.rest.repos.getCollaboratorPermissionLevel({ owner, repo, username });
    return data.permission;
  } catch (error) {
    if (error.status === 404) return 'none';
    throw error;
  }
}

/**
 * Resolves and authorizes a Codex PR review from:
 * - `pull_request_target` / `pull_request` (opened, synchronize, reopened, ready_for_review)
 * - `issue_comment` (created, with `@codex review`)
 * - `workflow_dispatch` (with `pull_request_number`, optional `head_sha` and `focus`)
 */
export async function resolveReviewRequest({
  github,
  context,
  core,
  requestedNumber = '',
  expectedHeadSha = '',
  requestedFocus = '',
  reviewDrafts = false,
  allowExternalForkAutoReview = false,
}) {
  const { owner, repo } = context.repo;
  let commentId = '';

  const quiet = (reason) => {
    core.info(reason);
    core.setOutput('requested', 'false');
    return { requested: false, reason };
  };

  const refuse = async (reason) => {
    core.notice(reason);
    core.setOutput('requested', 'false');
    if (commentId) {
      await github.rest.reactions.createForIssueComment({
        owner,
        repo,
        comment_id: Number(commentId),
        content: 'confused',
      }).catch((error) => core.warning(`Could not react to comment: ${error.message}`));
    }
    return { requested: false, reason };
  };

  const eventName = context.eventName;
  const expected = String(expectedHeadSha ?? '').trim();
  if (expected && !HEX_SHA.test(expected)) {
    throw new Error(`Invalid expected head_sha: ${expected}`);
  }

  let number;
  let requester = '';
  let focus = '';
  let explicitRequest = false;

  if (eventName === 'pull_request_target' || eventName === 'pull_request') {
    const prPayload = context.payload.pull_request;
    number = Number(prPayload?.number);
    requester = String(prPayload?.user?.login || context.actor || '');
  } else if (eventName === 'issue_comment') {
    const { action, issue, comment } = context.payload;
    if (action !== 'created') return quiet('Only newly created comments trigger reviews.');
    if (!issue?.pull_request) return quiet('Comment is not on a pull request.');
    if (isBotUser(comment?.user)) return quiet('Ignoring bot comment.');
    const parsed = parseReviewCommand(comment?.body);
    if (!parsed.requested) return quiet('Comment does not contain a @codex review request.');
    number = Number(issue.number);
    requester = String(comment.user.login || '');
    commentId = String(comment.id);
    focus = parsed.focus;
    explicitRequest = true;
  } else if (eventName === 'workflow_dispatch') {
    const raw = String(requestedNumber ?? '').trim();
    if (!/^[1-9][0-9]*$/.test(raw)) {
      throw new Error('A positive pull_request_number input is required for workflow_dispatch.');
    }
    number = Number(raw);
    requester = String(context.actor || '');
    focus = String(requestedFocus ?? '').trim().slice(0, MAX_FOCUS_LENGTH);
    explicitRequest = true;
  } else {
    return quiet(`Unsupported event: ${eventName}.`);
  }

  if (!Number.isSafeInteger(number) || number < 1) {
    throw new Error('A positive pull request number is required.');
  }

  if (explicitRequest) {
    const permission = await permissionOf(github, owner, repo, requester);
    if (!isTrustedPermission(permission)) {
      return refuse(`${requester} has ${permission} permission; write access is required to request a Codex review.`);
    }
  }

  const { data: pr } = await github.rest.pulls.get({
    owner,
    repo,
    pull_number: number,
    headers: { 'cache-control': 'no-cache' },
  });

  if (pr.state !== 'open') {
    return explicitRequest
      ? refuse(`Pull request #${number} is not open.`)
      : quiet(`Pull request #${number} is not open; skipping review.`);
  }

  if (!explicitRequest && pr.draft && !reviewDrafts) {
    return quiet(`Pull request #${number} is a draft; skipping automatic review.`);
  }

  if (!explicitRequest && !isSameRepository(pr, owner, repo) && !allowExternalForkAutoReview) {
    const permission = await permissionOf(github, owner, repo, pr.user?.login);
    if (!isTrustedPermission(permission)) {
      return quiet(
        `Pull request #${number} is from an external fork (${pr.user?.login || 'unknown'}); `
        + 'a maintainer can comment "@codex review" to review it.',
      );
    }
  }

  if (expected && pr.head.sha.toLowerCase() !== expected.toLowerCase()) {
    return quiet(
      `Pull request #${number} head moved from ${expected} to ${pr.head.sha}; skipping stale request.`,
    );
  }

  const outputs = {
    requested: 'true',
    number: String(pr.number),
    head_sha: pr.head.sha,
    base_ref: pr.base.ref,
    comment_id: commentId,
    focus,
    requester,
  };
  for (const [key, value] of Object.entries(outputs)) {
    core.setOutput(key, value);
  }
  core.info(`Authorized Codex review for PR #${pr.number} at ${pr.head.sha} (${eventName} by ${requester}).`);
  return { ...outputs, requested: true };
}
