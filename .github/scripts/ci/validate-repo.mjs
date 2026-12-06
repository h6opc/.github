#!/usr/bin/env node
// Validates h6opc/.github repository invariants:
// 1. All JSON files parse cleanly.
// 2. Every workflow-templates/*.yml has a valid *.properties.json and icon SVG.
// 3. Every third-party `uses:` is pinned by a full 40-char commit SHA.
// 4. Every `actions/checkout` explicitly sets `persist-credentials: false`.
// 5. No plaintext private keys or API tokens appear in tracked files.

import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const PINNED_SHA_USES = /^[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+(?:\/[A-Za-z0-9_./-]+)?@[0-9a-f]{40}$/;
const INTERNAL_H6OPC_USES = /^h6opc\/\.github\/\.github\/(?:workflows|actions)\/[A-Za-z0-9_./-]+@(?:v[0-9]+|[0-9a-f]{40})$/;

const SECRET_PATTERNS = [
  { name: 'PEM private key', re: /-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----/ },
  { name: 'age secret key', re: /AGE-SECRET-KEY-1[0-9A-Z]{20,}/ },
  { name: 'GitHub PAT', re: /\b(?:ghp|gho|ghu|ghs)_[A-Za-z0-9]{20,}\b/ },
  { name: 'GitHub fine-grained PAT', re: /\bgithub_pat_[A-Za-z0-9_]{20,}\b/ },
  { name: 'OpenAI API key', re: /\bsk-(?:proj-|agent-)?[A-Za-z0-9_-]{20,}\b/ },
];

function walkFiles(dir, ignoreDirs = new Set(['.git', 'node_modules'])) {
  const out = [];
  if (!fs.existsSync(dir)) return out;
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    if (ignoreDirs.has(entry.name)) continue;
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) out.push(...walkFiles(full, ignoreDirs));
    else if (entry.isFile()) out.push(full);
  }
  return out;
}

export function checkUsesPinning(content, relPath, { allowH6opcTags = false } = {}) {
  const errors = [];
  const lines = content.split(/\r?\n/);
  for (let i = 0; i < lines.length; i += 1) {
    const match = /^\s*(?:-\s*)?uses:\s*['"]?([^\s#'"]+)['"]?/.exec(lines[i]);
    if (!match) continue;
    const ref = match[1];
    if (ref.startsWith('./')) continue;
    if (PINNED_SHA_USES.test(ref)) continue;
    if (allowH6opcTags && INTERNAL_H6OPC_USES.test(ref)) continue;
    errors.push(`${relPath}:${i + 1}: unpinned action/workflow reference "${ref}"`);
  }
  return errors;
}

export function checkCheckoutPersistCredentials(content, relPath) {
  const errors = [];
  const lines = content.split(/\r?\n/);
  for (let i = 0; i < lines.length; i += 1) {
    const match = /^(\s*)(?:-\s*)?uses:\s*actions\/checkout@/.exec(lines[i]);
    if (!match) continue;
    const baseIndent = match[1].length;
    let found = false;
    for (let j = i + 1; j < lines.length; j += 1) {
      const line = lines[j];
      if (!line.trim() || /^\s*#/.test(line)) continue;
      const indent = line.match(/^(\s*)/)[1].length;
      if (indent <= baseIndent && /^\s*-\s/.test(line)) break;
      if (indent < baseIndent) break;
      if (/^\s*persist-credentials:\s*false\b/.test(line)) {
        found = true;
        break;
      }
    }
    if (!found) {
      errors.push(`${relPath}:${i + 1}: actions/checkout is missing "persist-credentials: false"`);
    }
  }
  return errors;
}

export function checkSecretLeaks(content, relPath) {
  const errors = [];
  for (const { name, re } of SECRET_PATTERNS) {
    if (re.test(content)) {
      errors.push(`${relPath}: potential plaintext ${name} detected`);
    }
  }
  return errors;
}

export function checkCompositeActionOutputs(content, relPath) {
  const errors = [];
  const lines = content.split(/\r?\n/);
  let inOutputs = false;
  for (let i = 0; i < lines.length; i += 1) {
    const line = lines[i];
    if (!line.trim() || /^\s*#/.test(line)) continue;
    if (/^outputs\s*:/.test(line)) {
      inOutputs = true;
      continue;
    }
    if (/^[A-Za-z0-9_-]+\s*:/.test(line)) {
      inOutputs = false;
      continue;
    }
    if (inOutputs && /\bgithub\.action_path\b/.test(line)) {
      errors.push(
        `${relPath}:${i + 1}: composite action outputs must not reference github.action_path (it evaluates to empty in outputs; emit from a step into GITHUB_OUTPUT instead)`,
      );
    }
  }
  return errors;
}

export function validateRepository(rootDir) {
  const errors = [];
  const files = walkFiles(rootDir);

  for (const file of files) {
    const rel = path.relative(rootDir, file).split(path.sep).join('/');
    const text = fs.readFileSync(file, 'utf8');

    if (rel.endsWith('.json')) {
      try {
        JSON.parse(text);
      } catch (err) {
        errors.push(`${rel}: invalid JSON (${err.message})`);
      }
    }

    const isWorkflow = rel.startsWith('.github/workflows/') && (rel.endsWith('.yml') || rel.endsWith('.yaml'));
    const isAction = rel.startsWith('.github/actions/') && rel.endsWith('/action.yml');
    const isTemplate = rel.startsWith('workflow-templates/') && (rel.endsWith('.yml') || rel.endsWith('.yaml'));

    if (isWorkflow || isAction || isTemplate) {
      errors.push(...checkUsesPinning(text, rel, { allowH6opcTags: isTemplate }));
      errors.push(...checkCheckoutPersistCredentials(text, rel));
    }
    if (isAction) {
      errors.push(...checkCompositeActionOutputs(text, rel));
    }

    if (rel !== '.github/scripts/ci/test.mjs' && rel !== '.github/scripts/ci/validate-repo.mjs') {
      errors.push(...checkSecretLeaks(text, rel));
    }
  }

  // Validate workflow-templates pairs and icons.
  const templatesDir = path.join(rootDir, 'workflow-templates');
  if (fs.existsSync(templatesDir)) {
    const entries = fs.readdirSync(templatesDir);
    const ymls = entries.filter((name) => name.endsWith('.yml') || name.endsWith('.yaml'));
    for (const yml of ymls) {
      const stem = yml.replace(/\.(?:ya?ml)$/, '');
      const propsFile = `${stem}.properties.json`;
      const propsPath = path.join(templatesDir, propsFile);
      if (!fs.existsSync(propsPath)) {
        errors.push(`workflow-templates/${yml}: missing companion ${propsFile}`);
        continue;
      }
      try {
        const props = JSON.parse(fs.readFileSync(propsPath, 'utf8'));
        if (typeof props.name !== 'string' || !props.name.trim()) {
          errors.push(`workflow-templates/${propsFile}: missing non-empty "name"`);
        }
        if (typeof props.description !== 'string' || !props.description.trim()) {
          errors.push(`workflow-templates/${propsFile}: missing non-empty "description"`);
        }
        if (props.iconName) {
          const svgPath = path.join(templatesDir, `${props.iconName}.svg`);
          if (!fs.existsSync(svgPath)) {
            errors.push(`workflow-templates/${propsFile}: icon "${props.iconName}.svg" not found`);
          }
        }
      } catch (err) {
        errors.push(`workflow-templates/${propsFile}: ${err.message}`);
      }
    }
  }

  return errors;
}

if (process.argv[1] === fileURLToPath(import.meta.url)) {
  const rootDir = process.argv[2] || process.cwd();
  const errors = validateRepository(rootDir);
  if (errors.length) {
    for (const err of errors) console.error(`ERROR: ${err}`);
    process.exit(1);
  }
  console.log('All repository workflow, template, pinning, and secret hygiene checks passed.');
}
