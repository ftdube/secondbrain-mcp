# Rebuild

From an empty workstation to a running server. This repository holds the server, its sidecars and a Compose file; Kubernetes manifests live in the deploying GitOps repository, not here.

**Rehearsal status:** not rehearsed from this page.

## Inputs

| Input | Needed for | Where it lives |
|---|---|---|
| The vault's git repository | Indexing (git-sync) and writes (push-sync) | Your git host; `GIT_REPO_URL` in `.env` |
| A read-only deploy key | git-sync (NFR-SEC-7) | Generated per [README](README.md#sidecars); `GITSYNC_SSH_KEY_PATH` |
| A read-write deploy key | push-sync | Your git host; `SSH_KEY_PATH` |
| An OIDC issuer (Dex) with a client for this server | Auth (BRD §9.8) | `DEX_ISSUER`, `MCP_CLIENT_ID` |
| The token `sub` of each user allowed in | Auth (BRD FR-AUTH-7) | `ALLOWED_SUBJECTS`; a request from an unlisted user is rejected and logs its `sub` |
| The Renovate GitHub App (Mend-hosted), and read access to the public preset `renovate.json` extends | Dependency update pull requests; not needed to build or run | The repository owner's GitHub account; install the app only once `renovate.json` is on `main`, or it opens an onboarding pull request with its own default config |

## Workstation

1. Clone the repository.
2. `pip install -r requirements.txt -r requirements-dev.txt`, then `ruff check server.py` and `pytest tests/` — the lint and tests CI runs. Python must match the `Dockerfile`'s version (`scripts/ci-python-matches-dockerfile.sh`).
3. Run locally: [README, "Running locally"](README.md#running-locally). Environment variables: [README](README.md#environment-variables) and `.env.example`; `compose.yaml` is authoritative for the sidecars' variables.

## Deploy

Build the server image (`Dockerfile`) and the push-sync image (`sidecars/Dockerfile`), then deploy them from the GitOps repository alongside Dex. Mount the push-sync key with `defaultMode: 0400` (NFR-SEC-2) and set `GITSYNC_LINK=vault` on git-sync (`AGENTS.md`).

## Proposals

Applying proposals runs on a workstation against a local vault clone: `make apply-proposals VAULT_REPO=<path>` (`make proposals` previews).
