# h6opc/.github

Organization-wide GitHub Actions reusable workflows, composite actions, starter workflow templates, and OrbStack Kubernetes ARC runner definitions shared by all `h6opc/*` repositories.

## Contents

| Path | Purpose |
| --- | --- |
| [`profile/README.md`](profile/README.md) | Organization profile displayed on `https://github.com/h6opc`. |
| [`.github/workflows/codex-review.yml`](.github/workflows/codex-review.yml) | Reusable self-hosted Codex PR review workflow (`opened`, `synchronize`, `reopened`, `@codex review`, `workflow_dispatch`). |
| [`.github/workflows/ci-go.yml`](.github/workflows/ci-go.yml) | Reusable Go CI (`go mod download`, `go vet`, `go test`, optional `-race` and build). |
| [`.github/workflows/ci-terraform.yml`](.github/workflows/ci-terraform.yml) | Reusable Terraform CI (`fmt -check`, `init`, `validate`, optional read-only `plan` summary). |
| [`.github/workflows/ci-node.yml`](.github/workflows/ci-node.yml) | Reusable Node.js CI (`npm`/`pnpm`/`yarn`, optional Playwright, lint, typecheck, test, build). |
| [`.github/workflows/ci-flutter.yml`](.github/workflows/ci-flutter.yml) | Reusable Flutter CI (`pub get`, `dart analyze`, `flutter test`, optional Android/iOS debug builds). |
| [`.github/workflows/ci.yml`](.github/workflows/ci.yml) | Self-validation CI for `h6opc/.github` (`actionlint`, script syntax, repo policy validator, Node & Python unit tests). |
| [`.github/actions/setup-sops/`](.github/actions/setup-sops/action.yml) | Composite action installing SHA-256 verified `sops` (`3.13.3`) and `age` (`1.4.0`), plus `with-sops-env.sh` and `decrypt-sops-var.sh`. |
| [`.github/actions/attest-main-ci/`](.github/actions/attest-main-ci/action.yml) | Composite action verifying workspace `HEAD`, `main` branch tip, and passing same-repo CI run before releasing. |
| [`.github/actions/setup-terraform/`](.github/actions/setup-terraform/action.yml) | Composite action installing pinned Terraform (`1.15.8`) with automation defaults, plugin cache, and optional local mirror. |
| [`.github/actions/terraform-state/`](.github/actions/terraform-state/action.yml) | Composite action managing SOPS-sealed Terraform state on dedicated orphan branches with strict CAS fast-forward commits. |
| [`workflow-templates/`](workflow-templates/) | Starter workflows offered in **Actions → New workflow** across all `h6opc` repositories. |
| [`arc/`](arc/README.md) | OrbStack Kubernetes ARC runner `Dockerfile` and Helm `values.yaml` for `https://github.com/h6opc`. |

## Quick Start for Caller Repositories

Reference reusable workflows and composite actions through the stable major tag `@v1` (or pin a full 40-character commit SHA). This repository itself stays `public`, holds zero secrets, and is updated via direct pushes to `main` (validated by `.github/workflows/ci.yml`).

### 1. Codex PR Review

Copy [`workflow-templates/codex-review.yml`](workflow-templates/codex-review.yml) into `.github/workflows/codex-review.yml` (or pick **h6opc Codex PR review** from **Actions → New workflow**). In line with the organization's single-secret rule (`SOPS_AGE_KEY` is the sole GitHub Org Secret), store `OPENAI_API_KEY` in a repository SOPS JSON file encrypted with the canonical `h6opc` age public key:

```yaml
jobs:
  review:
    if: >-
      github.event_name == 'pull_request_target'
      || (github.event_name == 'workflow_dispatch' && inputs.pull_request_number != '')
      || (github.event_name == 'issue_comment'
          && github.event.issue.pull_request != null
          && contains(github.event.comment.body, '@codex'))
    permissions:
      checks: write
      contents: read
      issues: write
      pull-requests: write
    uses: h6opc/.github/.github/workflows/codex-review.yml@v1
    with:
      pull_request_number: ${{ inputs.pull_request_number }}
      head_sha: ${{ inputs.head_sha }}
      focus: ${{ inputs.focus }}
      openai-key-sops-path: .github/secrets/codex.json.sops
      review-instructions: 'Describe your repository contracts and high-risk areas.'
    secrets:
      SOPS_AGE_KEY: ${{ secrets.SOPS_AGE_KEY }}
```

Security invariants of `codex-review.yml`:
- Checks out only the **trusted base branch** (`base_tip_sha`); PR head objects are fetched into a temporary bare repository to generate `pr.diff`, then deleted before Codex runs. Pull-request code is never checked out or executed.
- External fork PRs opened by non-writers do not trigger automatic reviews; a maintainer with write access can explicitly request one by commenting `@codex review` (optionally followed by focus instructions).
- Quoted occurrences of `@codex review` inside fenced code blocks, indented code, block quotes, or inline code spans are ignored.
- `@mentions` in Codex output are neutralized before publishing PR reviews and Check Runs.
- Decrypts `OPENAI_API_KEY` inside the review job from `inputs.openai-key-sops-path` at trusted `base_tip_sha` using `secrets.SOPS_AGE_KEY` (direct `secrets.OPENAI_API_KEY` also remains supported for callers outside `h6opc`).

### 2. Language Build & Test Workflows

All build/test reusable workflows default to `runner: h6opc-orbstack-amd64` (and `macos-runner: h6opc-macos-arm64` for Flutter iOS builds). Override `runner` when needed:

- **Go**: `uses: h6opc/.github/.github/workflows/ci-go.yml@v1`
- **Terraform**: `uses: h6opc/.github/.github/workflows/ci-terraform.yml@v1`
- **Node.js**: `uses: h6opc/.github/.github/workflows/ci-node.yml@v1`
- **Flutter**: `uses: h6opc/.github/.github/workflows/ci-flutter.yml@v1`

### 3. Serial Merge-to-`main` Releases

- **Script/CLI delivery repos**: start from [`workflow-templates/release.yml`](workflow-templates/release.yml) (`attest-main-ci@v1` + `setup-sops@v1` + `with-sops-env.sh`).
- **Terraform repos**: start from [`workflow-templates/release-terraform.yml`](workflow-templates/release-terraform.yml), which implements the three-stage Orphan State CAS pattern (`backend "local" {}`, `deploy` with `contents: read` + `SOPS_AGE_KEY`, `checkpoint` with `contents: write` and zero secrets, `terraform-state@v1`, and `decrypt-sops-var.sh` for SOPS-encrypted `INFRA_*` Org Variables).

## Security & Supply-Chain Conventions

- Pin every third-party `uses:` by full 40-character commit SHA (enforced by CI).
- Set `persist-credentials: false` on every `actions/checkout` (enforced by CI).
- Keep workflow `permissions` minimal (`contents: read` or `{}` at workflow level, narrow grants per job).
- Never interpolate untrusted inputs or GitHub event fields directly into `run:` shell commands; pass them through `env:`.
- Keep `SOPS_AGE_KEY` as the sole GitHub Org Secret; store all repository credentials and Terraform state encrypted with the single canonical `h6opc` age public key.

## Local Verification

```bash
actionlint
node .github/scripts/ci/validate-repo.mjs
node --test .github/scripts/codex-review/test.mjs .github/scripts/ci/test.mjs
python3 -I -m unittest discover -s .github/actions/attest-main-ci/tests -v
python3 -I -m unittest discover -s .github/actions/terraform-state/tests -v
```
