# Next Steps

## Phases

| Phase | Stack | RAM | Trigger |
|---|---|---|---|
| **1a** ✅ deployed | FTS5 only | ~80 MB | — |
| 1b | + `nomic-embed-text` (Ollama, private network) + sqlite-vec + RRF | ~100 MB (est.) | Baseline recall@5 measured on the labelled question set; accepted only on a gain |
| 2a | sqlite-vec → Qdrant | ~280 MB + 80 MB | >300 notes or re-embed cost on restart |
| 2b | + Ollama reranker on external PC | ~100 MB + PC | Quality still insufficient |

## Phase 1b trigger monitoring

The miss rate stopped being a trigger once `search` fills with any-word matches (FR-SRCH-6): a query sharing one word with the vault now returns something, relevant or not. Recall is measured instead (BRD §14):

1. Run with `SEARCH_LOG_PATH` set until ~30 real questions are logged.
2. Pair each with the section that answers it. Freeze the set before scoring it.
3. Score recall@5 on the current search: that is the baseline. Phase 1b ships only if it beats it on the same set.

Trigger: ~30 logged questions. Tracked in #101.

### Scoring: `scripts/recall_eval.py`

The question set is a TOML or YAML file kept outside this repository, since its questions paraphrase private notes (`recall-set*` is git-ignored as a guard). Its SHA-256 is the frozen set's identity: a comparison against a baseline scored on any other file is refused.

```toml
version = "2027-01"
k = 5
index_noise = ["_map.md", "context.md"]   # reported separately, never removed from the score

[bar]                       # committed before the baseline run; never moved afterwards
min_gain_queries = 3        # one query is ~3 points on 30, so +1 or +2 is noise
token_guardrail = "no_loss" # exact-identifier queries may not regress
control_ceiling = 0.2       # default; above it the check cannot fail (exit 2)
max_empty_share = 0.5       # default; above it the input vanished (exit 3)

[[queries]]
id = "q01"
kind = "nl"                 # "nl" one note answers, "multi" spans notes, "token" exact identifier
source = "log"              # "log", "blind" or "drafted"
query = "which machine runs the embedding model"
gold = [{ path = "Infra/Hosts.md", headings = ["Hosts"] }]  # no headings: any section counts
```

```sh
SECONDBRAIN_MCP_TOKEN=... scripts/recall_eval.py --set recall-set.toml \
    --endpoint https://<host>/mcp --record raw-fts5.json --out fts5.json    # baseline
scripts/recall_eval.py --set recall-set.toml --replay raw-1b.json \
    --out 1b.json --compare fts5.json                                       # Phase 1b
```

A hit is a gold path and heading in the top k blocks `search` returns. Exit codes: 0 ok or bar passed, 1 bar failed, 2 the negative control (each query scored against the gold of the next query with a different gold note) beat its ceiling so the check cannot fail, 3 bad input, including an index that returns nothing or an output format the parser no longer reads.

## Phase 1b detail

Add `sqlite-vec`, `nomic-embed-text` embeddings from an Ollama endpoint on the private network (set by env var, with its caller token), RRF merge, wikilink adjacency table.

- **Prefixes:** chunks embed as `search_document: …`, queries as `search_query: …`. The model is trained on them; without them recall drops.
- **Cache:** vectors keyed by chunk content hash **and the model's digest** (from Ollama's `/api/tags`), on a PVC (`/data` is an emptyDir today). A restart or sync re-embeds only changed chunks; a model update on the Ollama host re-embeds everything instead of mixing old vectors with new queries.
- **Window:** Ollama cuts a chunk longer than the model's 2,048-token context without an error, so the vector misses its tail. Split such a chunk at a sub-heading or paragraph boundary before embedding, and count the splits in a metric or log as the record, never in place of the split.
- **Fallback:** the query embedding has a short timeout; on failure `search` returns keyword results and says semantic search was unavailable (BRD NFR-SRCH-1).

Chosen 2026-12-10 over in-process ONNX `all-MiniLM-L6-v2`; why in `BRD.md` revision 1.17.

## propose_edit tool — ✅ implemented and merged, real-world validated

5th MCP tool, gated behind human review: drafts a find/replace edit against a note in the read-only vault mirror, emits a git-format diff (no git in server — pure function of current content + edits), and routes it through the existing outbox→push-sync transport into a `Proposals/` queue instead of `Inbox/`. Applied out of band via `scripts/apply_proposals.py` (`git apply --3way`), never by a model in the loop.

Built: `server.py` (`propose_edit`, `_make_diff`), `sidecars/push-sync.sh` + `compose.yaml` (`PROPOSALS_DIR` routing), `scripts/apply_proposals.py`, `Makefile` (`proposals`, `apply-proposals`), `AGENTS.md` gate rule, README, tests (`tests/test_server.py`, `tests/test_apply_proposals.py`).

**Correctness fix found during implementation:** the diff's `index` line must NOT be a real git blob hash. A real hash lets `git apply --3way` locate the historical blob and attempt a genuine content merge on drift — verified this silently writes `<<<<<<<` conflict markers into the note while `--check` reports it clean. Fixed by using a dummy `index 0000000..0000000` line, which forces plain context matching: drift is now rejected cleanly (exit 1, no mutation) instead of merged. Regression-tested in `test_apply_proposals.py::test_drifted_apply_never_writes_conflict_markers`.

**F8 (multi-file atomic proposals) — ✅ implemented.** Signature changed from `propose_edit(path, edits, rationale)` to `propose_edit(edits, rationale)` where each edit is `{path, old, new}`; edits sharing a path apply in order, edits across paths become one combined `Proposals/*.patch.md` with multiple `diff --git` blocks.

**Second correctness fix found while building F8:** `git apply` is NOT atomic across files within one patch — verified a bare `git apply` on a patch with one drifted file among several still mutates the earlier, non-drifted files before failing on the later one. Atomicity for F8 depends entirely on `apply_proposals.main()` always calling `check()` (a full-patch dry run) before `apply_one()` and skipping the apply outright if check fails — never on git's own guarantees. Documented as a hard invariant in `AGENTS.md` and regression-tested in `test_apply_proposals.py::test_multi_file_patch_atomic_when_one_file_drifted`.

**Real end-to-end validation — done.** Ran the actual pipeline (not just unit tests) against real proposals from the live vault: `apply_proposals.py` correctly checked and applied real `Proposals/*.patch.md` content. Confirmed the patch format is a genuine, directly-appliable git diff.

**Third correctness fix, found in a follow-up gap audit after adding file-creation (FR-PROP-6/9):** for a *create* diff, the base is declared directly as `/dev/null` in the diff text, not looked up via the index line's blob hash — so the dummy-hash trick above does not protect a create the way it protects an edit. `git apply --3way` could always reconstruct an empty base for it and would silently 3-way-merge a drifted create-target, writing `<<<<<<<` conflict markers into the file while `check()` still reported clean. Fixed in `apply_proposals.py` with an explicit pre-check that rejects a create whose target already exists on disk, before git ever sees the patch. Regression-tested in `test_apply_proposals.py::test_drifted_create_apply_never_writes_conflict_markers`.

Note: the original "saves quota by shifting work to Claude.ai" rationale is retracted — Claude Code, Claude.ai, and Cowork share one subscription usage pool, so a draft-then-integrate split with a model on both ends burns *more* tokens, not less. The actual justification is the human-review gate on AI edits to load-bearing notes, plus mobile-first drafting.

Full original requirements (F1-F8, N1-N7) and validation plan (V1-V7) in vault `Inbox/propose_edit-pipeline---concept-requirements-validation.md`.

## Vault Path Blacklist — real-world validation

`VAULT_BLACKLIST` env var (comma-separated vault-relative directory prefixes) excludes matching notes from indexing, `read_note`, and `propose_edit`. Lives entirely inside `_resolve_in_vault`, so `read_note`/`propose_edit` inherit it with zero tool-specific code; `build_index` gets a matching exclusion, additive to the existing `Chat Archive` indexing-only exclusion. Full spec in `BRD.md` §9.10 (FR-BLK-1..5, NFR-BLK-1..3, all now Implemented).

**Bug found and fixed same-day:** a leading slash in an entry (e.g. `/Private/Journal` instead of `Private/Journal`) produced `Path("/Private/Journal").parts == ("/", "Private", "Journal")`, which would never match a real relative path's parts — a plausible operator typo would silently blacklist nothing. Fixed by stripping leading slashes during parsing (`_parse_blacklist`), regression-tested.

**Not yet done:** real end-to-end validation — mounting an actual vault with a real blacklisted directory (one already restricted by convention in the vault's own `context.md`) and confirming it's actually unreachable via a live Claude session, not just unit tests against synthetic fixtures. Trigger: before relying on this to actually hide anything, test IRL against a real deployment.

## Second deployment — allowlist view

A second deployment of the same image, configured with an **allowlist** rather than the existing denylist, reachable only over the private network.

The denylist (`VAULT_BLACKLIST`) is the right default for an operator-facing deployment: everything is served unless excluded, and a forgotten exclusion is a leak. For a deployment consumed by other software rather than by the operator, that default inverts — nothing should be served unless named, so a forgotten entry is a missing answer rather than an exposure.

Same image, different configuration. If this needs a code change beyond an env var, the allowlist has been designed wrong.

**Open question:** whether network restriction alone is sufficient authorisation for that deployment, or whether it needs the OIDC path the operator-facing one uses. Decide when it is built, not before — the answer depends on what consumes it.

**Trigger:** something other than the operator needs to query it.

## Housekeeping — extract push-sync to its own repo

Trigger: CI publishing two unrelated images from one repo is messy.
Move `sidecars/` to a standalone `push-sync` repo with its own CI. Reference it from here as an external dependency in the README and compose.yaml.

## Security/observability gaps ported from `vault-publisher`'s BRD

Found via a comparative gap audit (document v1.12); full detail in `BRD.md` §9.11/§12 (NFR-SEC-7, FR-OBS-1, NFR-OBS-1/2) and `RISKS.md` RISK-11..14.

- **`/health` readiness signal** (issue #59) — trigger: next time `server.py`'s startup/indexing path is touched.
- **Reindex staleness gauge** (issue #60) — trigger: next time a new Prometheus metric is added anyway (bundle it in).
- **Formal RAM bound + K8s resource limits** (issue #61) — trigger: once this service's own K8s manifests exist in-repo (they don't yet — `compose.yaml` is the only deployment config currently checked in).

