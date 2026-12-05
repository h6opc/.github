# h6opc

Platform infrastructure, shared deployment tooling, and product delivery repositories for the h6opc ecosystem.

## Repository Architecture

Repositories are organized into explicit layers with single-purpose ownership and strict least-privilege credential boundaries:

| Layer | Repositories | Role |
| --- | --- | --- |
| **Foundation** | [`.github`](https://github.com/h6opc/.github) | Public org-wide reusable workflows, composite actions, starter templates, and OrbStack ARC runner definitions. |
| **Layer 0 · Packages (`pkg`)** | `models-player`, `forge-picker`, `infra-globe`, `tf-providers` | Reusable frontend ESM SDK packages and custom Terraform providers / release CLIs. |
| **Layer 1 · External Releases (`releases`)** | `release` | Package mirroring, signing, and Volcengine TOS repository indexing for external upstreams and third-party packages. |
| **Layer 2 · Cloud Infrastructure (`infra`)** | `infra` | Shared Volcengine, AliCloud, and Google cloud foundations, TLS renewal, DNS, and SOPS-encrypted Org Variable outputs. |
| **Layer 3 · Platform Deployment (`deployment`)** | `deployment` | Path-scoped rolling host deployments for GizClaw environments, TiKV, Coturn relays, and observability stacks using orphan state branches. |
| **Layer 4 · Business & Product** | `forge`, `litelink-app`, `litelink-server`, `litelink-website`, `litelink-wxmp`, `h106`, `gizregistry`, `h6infra`, `gizlet-mirror` | Co-located product source, deployments, and configuration resources with merge-to-`main` automated delivery. |

## Engineering & CI/CD Standards

- **Self-hosted execution**: Workflows run on organization OrbStack Kubernetes ARC (`h6opc-orbstack-amd64`) and macOS arm64 (`h6opc-macos-arm64`) runners.
- **Required PR gates**: Every repository runs Codex PR Review (`opened`, `synchronize`, `reopened`, plus `@codex review` comments) alongside language-specific Build & Test checks before merge.
- **Serial, attested releases**: Merges to `main` verify exact commit SHA, branch HEAD, and passing CI before decrypting scoped SOPS+age credentials and running idempotent release/deploy jobs with `cancel-in-progress: false`.
- **Supply-chain hygiene**: Every third-party GitHub Action is pinned to a full 40-character commit SHA, every `actions/checkout` disables credential persistence, and plaintext credentials are never committed.
