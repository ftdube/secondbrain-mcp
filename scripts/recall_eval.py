#!/usr/bin/env python3
"""Recall@k of the `search` tool on a frozen question set (BRD §14). Usage in next-steps.md."""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import sys
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any

# nl: one note answers; multi: the answer spans notes, and any one listed gold in the top k
# counts (by_kind reports it apart); token: exact-identifier guardrail.
KINDS = ("nl", "multi", "token")

EXIT_OK = 0
EXIT_BAR_FAILED = 1
EXIT_CANNOT_FAIL = 2  # the negative control scored above its ceiling
EXIT_BAD_INPUT = 3

# Mirrors server.search's block header: **path** — heading
_HEADER = re.compile(r"^\*\*(?P<path>[^*\n]+?)\*\*\s+—\s?(?P<heading>.*?)\s*$")


class EvalError(Exception):
    """Any input problem: maps to EXIT_BAD_INPUT."""


@dataclass(frozen=True)
class Gold:
    path: str
    headings: tuple[str, ...]  # empty: any section of the note counts


@dataclass(frozen=True)
class Query:
    id: str
    kind: str  # one of KINDS
    source: str  # "log", "blind" or "drafted"
    text: str
    gold: tuple[Gold, ...]


@dataclass(frozen=True)
class Result:
    path: str
    heading: str


@dataclass(frozen=True)
class QuerySet:
    sha256: str
    version: str
    k: int
    min_gain_queries: int
    control_ceiling: float
    max_empty_share: float
    token_guardrail: str
    index_noise: tuple[str, ...]
    queries: tuple[Query, ...]


def _norm(text: str) -> str:
    return " ".join(text.split()).casefold()


def _gold(qid: str, g: Any) -> Gold:
    if not isinstance(g, dict) or not isinstance(g.get("path"), str) or not g["path"].strip():
        raise EvalError(f"{qid} has a gold without a path")
    heads = g.get("headings", [])
    if not isinstance(heads, list) or not all(isinstance(h, str) for h in heads):
        raise EvalError(f"{qid} gold {g['path']}: headings must be a list of strings")
    return Gold(g["path"].strip(), tuple(h.strip() for h in heads))


def _parse_set(path: str, raw: bytes) -> Any:
    if not path.endswith((".yaml", ".yml")):
        try:
            return tomllib.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, tomllib.TOMLDecodeError) as e:
            raise EvalError(f"set file is not valid TOML: {e}") from e
    try:
        import yaml  # dev-only dependency, needed for YAML sets alone
    except ImportError as e:
        raise EvalError("a YAML set needs PyYAML (requirements-dev.txt)") from e
    try:
        return yaml.safe_load(raw)
    except yaml.YAMLError as e:
        raise EvalError(f"set file is not valid YAML: {e}") from e


def load_set(path: str) -> QuerySet:
    """Load and validate a TOML or YAML question set; its SHA-256 identifies the frozen set."""
    try:
        with open(path, "rb") as fh:
            raw = fh.read()
    except OSError as e:
        raise EvalError(f"cannot read set file {path}: {e}") from e
    doc = _parse_set(path, raw)
    if not isinstance(doc, dict):
        raise EvalError("set file must be a table of settings and queries")

    k = doc.get("k", 5)
    if not isinstance(k, int) or isinstance(k, bool) or k < 1:
        raise EvalError("k must be a positive integer")
    bar = doc.get("bar", {})
    if not isinstance(bar, dict):
        raise EvalError("bar must be a table")
    # The bar is committed in the set, before any run, so a result cannot move it.
    min_gain = bar.get("min_gain_queries")
    if not isinstance(min_gain, int) or isinstance(min_gain, bool) or min_gain < 1:
        raise EvalError("bar.min_gain_queries must be committed as a positive integer before any run")
    # Thresholds live in the frozen set, not on the command line, so a run cannot loosen them.
    ceilings = {}
    for key, default in (("control_ceiling", 0.2), ("max_empty_share", 0.5)):
        val = bar.get(key, default)
        if isinstance(val, bool) or not isinstance(val, int | float) or not 0 <= val < 1:
            raise EvalError(f"bar.{key} must be a number from 0 up to, not including, 1")
        ceilings[key] = float(val)
    guardrail = bar.get("token_guardrail", "no_loss")
    if guardrail not in ("no_loss", "off"):
        raise EvalError("bar.token_guardrail must be 'no_loss' or 'off'")

    noise = doc.get("index_noise", [])
    if not isinstance(noise, list) or not all(isinstance(p, str) for p in noise):
        raise EvalError("index_noise must be a list of note paths")

    items = doc.get("queries")
    if not isinstance(items, list):
        raise EvalError("set file needs [[queries]] entries")
    queries: list[Query] = []
    ids: set[str] = set()
    texts: set[str] = set()
    for i, item in enumerate(items):
        if not isinstance(item, dict):
            raise EvalError(f"queries[{i}] is not a table")
        qid, text = item.get("id"), item.get("query")
        if not isinstance(qid, str) or not qid:
            raise EvalError(f"queries[{i}] has no id")
        if not isinstance(text, str) or not text.strip():
            raise EvalError(f"{qid} has no query text")
        if qid in ids or _norm(text) in texts:
            raise EvalError(f"{qid} duplicates an earlier id or query")
        ids.add(qid)
        texts.add(_norm(text))
        kind = item.get("kind", "nl")
        if kind not in KINDS:
            raise EvalError(f"{qid}: kind must be one of {', '.join(KINDS)}")
        golds = item.get("gold")
        if not isinstance(golds, list) or not golds:
            raise EvalError(f"{qid} has no gold")
        queries.append(Query(qid, kind, str(item.get("source", "unknown")),
                             text.strip(), tuple(_gold(qid, g) for g in golds)))
    if len(queries) < 2:
        raise EvalError("the negative control needs at least two queries")

    return QuerySet(
        sha256=hashlib.sha256(raw).hexdigest(),
        version=str(doc.get("version", "unversioned")),
        k=k,
        min_gain_queries=min_gain,
        **ceilings,
        token_guardrail=guardrail,
        index_noise=tuple(noise),
        queries=tuple(queries),
    )


def parse_results(raw: str) -> list[Result]:
    """Ranked results as the client sees them, one per block header; snippet text is ignored."""
    out = []
    for block in raw.split("\n\n"):
        m = _HEADER.match(block.split("\n", 1)[0])
        # A snippet keeps a note's blank lines, so a bold lead line like "**Tip** — ..." can open
        # a block; only an indexed note path (*.md) is a result.
        if m and m["path"].strip().casefold().endswith(".md"):
            out.append(Result(m["path"].strip(), m["heading"].strip()))
    return out


def hit_rank(results: list[Result], golds: tuple[Gold, ...], k: int) -> int | None:
    """1-based rank of the first gold within the top k, or None."""
    for rank, r in enumerate(results[:k], start=1):
        for g in golds:
            # Paths match exactly: the vault lives on a case-sensitive filesystem.
            if r.path == g.path and (
                not g.headings or any(_norm(r.heading) == _norm(h) for h in g.headings)
            ):
                return rank
    return None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    # urllib would resend the Authorization header to whatever host a redirect names.
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


class McpClient:
    """Minimal MCP streamable-HTTP client for the search tool; JSON or SSE replies."""

    def __init__(self, endpoint: str, token: str | None, timeout: float = 30.0) -> None:
        try:
            url = urllib.parse.urlsplit(endpoint)
            url.port  # noqa: B018 - parses the port, raising ValueError on a bad one
        except ValueError as e:
            raise EvalError(f"malformed endpoint {endpoint!r}: {e}") from e
        # The bearer token goes in cleartext over http, so only to an exact loopback host.
        if not url.hostname or not (
            url.scheme == "https" or (url.scheme == "http" and url.hostname in ("localhost", "127.0.0.1", "::1"))
        ):
            raise EvalError("endpoint must be https, or http on localhost for a port-forward")
        self.endpoint, self.token, self.timeout = endpoint, token, timeout
        self.session_id: str | None = None
        self.protocol_version = "2025-06-18"
        self.initialized = False
        self._id = 0

    def _post(self, payload: dict[str, Any]) -> dict[str, Any] | None:
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        if self.session_id:
            headers["Mcp-Session-Id"] = self.session_id
        # Required on every request after initialize, also by a stateless server with no session.
        if self.initialized:
            headers["MCP-Protocol-Version"] = self.protocol_version
        req = urllib.request.Request(self.endpoint, json.dumps(payload).encode(), headers, method="POST")
        try:
            with _OPENER.open(req, timeout=self.timeout) as resp:
                self.session_id = resp.headers.get("Mcp-Session-Id") or self.session_id
                body = resp.read().decode("utf-8", errors="replace")
                ctype = resp.headers.get("Content-Type", "")
        except urllib.error.HTTPError as e:
            raise EvalError(f"MCP server answered HTTP {e.code} to {payload['method']}") from e
        except (urllib.error.URLError, OSError) as e:
            raise EvalError(f"cannot reach MCP server: {e}") from e
        if "id" not in payload:
            return None
        for msg in _decode_body(body, ctype):
            if msg.get("id") == payload["id"]:
                if "error" in msg:
                    raise EvalError(f"MCP error on {payload['method']}: {msg['error']}")
                return msg
        raise EvalError(f"no reply to {payload['method']} in the server's response")

    def _call(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        self._id += 1
        reply = self._post({"jsonrpc": "2.0", "id": self._id, "method": method, "params": params})
        if reply is None:
            raise EvalError(f"no reply to {method}")
        result = reply.get("result", {})
        if not isinstance(result, dict):
            raise EvalError(f"MCP server sent a malformed result to {method}")
        return result

    def initialize(self) -> None:
        result = self._call("initialize", {"protocolVersion": self.protocol_version, "capabilities": {},
                                           "clientInfo": {"name": "recall-eval", "version": "1"}})
        version = result.get("protocolVersion", self.protocol_version)
        if not isinstance(version, str) or not version:
            raise EvalError("MCP server sent a malformed protocol version")
        self.protocol_version = version
        self.initialized = True
        self._post({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def search(self, query: str) -> str:
        return _tool_text(self._call("tools/call", {"name": "search", "arguments": {"query": query}}))


def _decode_body(body: str, content_type: str) -> list[dict[str, Any]]:
    if "text/event-stream" in content_type:
        msgs, data = [], []
        for line in body.splitlines() + [""]:
            if line.startswith("data:"):
                data.append(line[5:].lstrip())
            elif not line and data:
                try:
                    msg = json.loads("\n".join(data))
                except json.JSONDecodeError:
                    msg = None
                if isinstance(msg, dict):
                    msgs.append(msg)
                data = []
        return msgs
    try:
        msg = json.loads(body)
    except json.JSONDecodeError as e:
        raise EvalError("MCP server sent a body that is neither JSON nor SSE") from e
    msgs = msg if isinstance(msg, list) else [msg]
    if not all(isinstance(m, dict) for m in msgs):
        raise EvalError("MCP server sent JSON that is not a JSON-RPC message")
    return msgs


def _tool_text(result: Any) -> str:
    content = result.get("content", []) if isinstance(result, dict) else None
    if not isinstance(content, list) or not all(
        isinstance(c, dict) and (c.get("type") != "text" or isinstance(c.get("text"), str)) for c in content
    ):
        raise EvalError(f"search tool returned a malformed result: {str(result)[:200]}")
    if result.get("isError"):
        raise EvalError(f"search tool returned an error: {result}")
    structured = result.get("structuredContent")
    if isinstance(structured, dict) and isinstance(structured.get("result"), str):
        return structured["result"]
    return "\n".join(c["text"] for c in content if c.get("type") == "text")


def score(qset: QuerySet, raw: dict[str, str]) -> dict[str, Any]:
    """Score every query and run the negative control on the same responses."""
    missing = [q.id for q in qset.queries if q.text not in raw]
    if missing:
        raise EvalError(f"no response recorded for {', '.join(missing)}")
    parsed = {q.text: parse_results(raw[q.text]) for q in qset.queries}
    n = len(qset.queries)
    empty = sum(1 for q in qset.queries if not parsed[q.text])
    # An empty index, a degraded server or a changed output format must fail loudly, never score 0.
    if empty / n > qset.max_empty_share:
        raise EvalError(f"{empty} of {n} queries parsed to no results: empty index, degraded server, "
                        "or a changed output format")

    noise = {p.strip() for p in qset.index_noise}
    rows = []
    for q in qset.queries:
        res = parsed[q.text]
        rank = hit_rank(res, q.gold, qset.k)
        rows.append({
            "id": q.id, "kind": q.kind, "source": q.source, "query": q.text,
            "hit": rank is not None, "rank": rank,
            "gold_rank_any_depth": hit_rank(res, q.gold, len(res)),
            "hit_without_index_noise": hit_rank([r for r in res if r.path not in noise], q.gold, qset.k)
            is not None,
            "top": [f"{r.path} — {r.heading}" for r in res[: qset.k]],
        })

    # Negative control: each query is scored against the gold of the next query that shares
    # no gold path with it, so two questions answered by one note never count as chance.
    # If that still scores high, a hit cannot be told from chance.
    qs = qset.queries
    paths = [{g.path for g in q.gold} for q in qs]
    control = pairs = 0
    for i, q in enumerate(qs):
        j = next((j % n for j in range(i + 1, i + n) if not paths[i] & paths[j % n]), None)
        if j is not None:
            pairs += 1
            control += hit_rank(parsed[q.text], qs[j].gold, qset.k) is not None
    if pairs < 2:
        raise EvalError("the negative control needs at least two queries with distinct gold notes")
    hits = sum(r["hit"] for r in rows)
    tokens = [r for r in rows if r["kind"] == "token"]
    by_kind = {k: [r for r in rows if r["kind"] == k] for k in KINDS}
    return {
        "summary": {
            "queries": n, "hits": hits, "recall_at_k": round(hits / n, 4),
            "by_kind": {k: {"queries": len(v), "hits": sum(r["hit"] for r in v)} for k, v in by_kind.items()},
            "token_queries": len(tokens), "token_hits": sum(r["hit"] for r in tokens),
            "recall_without_index_noise": round(sum(r["hit_without_index_noise"] for r in rows) / n, 4),
            "control_hits": control, "control_pairs": pairs, "control_recall_at_k": round(control / pairs, 4),
            "control_ceiling": qset.control_ceiling, "empty_results": empty,
        },
        "rows": rows,
    }


def _is_count(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v >= 0


def control_failed(summary: dict[str, Any], qset: QuerySet) -> bool:
    """Unrounded control rate against the set's own ceiling; the rounded field is display only."""
    return summary["control_hits"] / summary["control_pairs"] > qset.control_ceiling


def compare(current: dict[str, Any], baseline: dict[str, Any], qset: QuerySet) -> tuple[bool, list[str]]:
    """Apply the bar committed in the set to a run against its baseline."""
    # Everything the decision uses comes from the frozen set or the baseline's per-query rows,
    # never from numbers or thresholds recorded in the baseline's summary.
    summary = baseline.get("summary") if isinstance(baseline, dict) else None
    rows = baseline.get("rows") if isinstance(baseline, dict) else None
    if not (isinstance(summary, dict) and isinstance(rows, list)
            and all(isinstance(r, dict) and isinstance(r.get("id"), str) and isinstance(r.get("hit"), bool)
                    for r in rows)
            and _is_count(summary.get("control_hits")) and _is_count(summary.get("control_pairs"))
            and summary["control_pairs"] > 0):
        raise EvalError("the baseline is not a report written by --out")
    if baseline.get("set_sha256") != current["set_sha256"]:
        raise EvalError("the baseline was scored on a different set file: the set is not frozen")
    if baseline.get("k") != current["k"]:
        raise EvalError("the baseline used a different k")
    if sorted(r["id"] for r in rows) != sorted(r["id"] for r in current["rows"]):
        raise EvalError("the baseline's queries differ from the set's")
    if control_failed(summary, qset):
        raise EvalError("the baseline failed its negative control, so it cannot serve as a reference")
    b_hits, c_hits = sum(r["hit"] for r in rows), current["summary"]["hits"]
    gain = c_hits - b_hits
    ok_gain = gain >= qset.min_gain_queries
    verdict = "pass" if ok_gain else "FAIL"
    reasons = [f"hits {b_hits} -> {c_hits} (gain {gain:+d}, bar +{qset.min_gain_queries}): {verdict}"]
    was_hit = {r["id"] for r in rows if r["hit"]}
    # Per query, not per count: a token gained elsewhere must not mask one lost.
    lost_tokens = [r["id"] for r in current["rows"] if r["kind"] == "token" and r["id"] in was_hit and not r["hit"]]
    ok_token = qset.token_guardrail == "off" or not lost_tokens
    if qset.token_guardrail == "no_loss":
        reasons.append(f"token queries lost: {', '.join(lost_tokens) or 'none'} (no loss): "
                       f"{'pass' if ok_token else 'FAIL'}")
    lost = [r["id"] for r in current["rows"] if r["id"] in was_hit and not r["hit"]]
    if lost:
        reasons.append(f"lost vs baseline: {', '.join(lost)}")
    return ok_gain and ok_token, reasons


def _read_json(path: str, what: str) -> Any:
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, json.JSONDecodeError) as e:
        raise EvalError(f"cannot read {what} {path}: {e}") from e


def _write_json(path: str, data: Any, what: str) -> None:
    # The file names private questions and vault paths: owner-only, also when it already exists.
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            os.fchmod(fd, 0o600)
            json.dump(data, fh, ensure_ascii=False, indent=1)
    except OSError as e:
        raise EvalError(f"cannot write {what} {path}: {e}") from e


def load_replay(path: str) -> dict[str, str]:
    """Recorded responses: {query: raw text} or {query: [[path, heading], ...]}."""
    data = _read_json(path, "replay file")
    if not isinstance(data, dict):
        raise EvalError("replay file must be a JSON object keyed by query text")
    out = {}
    for query, value in data.items():
        if isinstance(value, str):
            out[query] = value
        elif isinstance(value, list) and all(
            isinstance(p, list) and len(p) == 2 and all(isinstance(x, str) for x in p) for p in value
        ):
            out[query] = "\n\n".join(f"**{p}** — {h}" for p, h in value)
        else:
            raise EvalError(f"replay entry for {query!r} must be text or [path, heading] pairs")
    return out


def _print_report(report: dict[str, Any]) -> None:
    s, k = report["summary"], report["k"]
    print(f"set {report['set_version']} sha256 {report['set_sha256'][:12]}  k={k}  source={report['source']}")
    print(f"recall@{k}: {s['hits']}/{s['queries']} = {s['recall_at_k']:.0%}  ("
          + ", ".join(f"{kind} {v['hits']}/{v['queries']}" for kind, v in s["by_kind"].items()
                              if v["queries"]) + ")")
    print(f"without index noise (informational): {s['recall_without_index_noise']:.0%}")
    print(f"negative control: {s['control_hits']}/{s['control_pairs']} = {s['control_recall_at_k']:.0%}  "
          f"ceiling {s['control_ceiling']:.0%}")
    for r in report["rows"]:
        if not r["hit"]:
            deeper = r["gold_rank_any_depth"]
            print(f"  MISS {r['id']} [{r['kind']}] {r['query']!r}: "
                  f"{f'gold at rank {deeper}' if deeper else 'gold not returned'}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Recall@k of the search tool on a frozen question set.")
    ap.add_argument("--set", required=True, help="question set (TOML or YAML)")
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--endpoint", help="MCP streamable-HTTP endpoint")
    src.add_argument("--replay", help="JSON file of recorded responses")
    ap.add_argument("--token-env", default="SECONDBRAIN_MCP_TOKEN", help="env var holding the bearer token")
    ap.add_argument("--record", help="write the raw live responses here")
    ap.add_argument("--out", help="write the scored report (JSON) here")
    ap.add_argument("--compare", help="baseline report (JSON) to apply the committed bar against")
    args = ap.parse_args(argv)

    try:
        qset = load_set(args.set)
        if args.endpoint:
            client = McpClient(args.endpoint, os.environ.get(args.token_env))
            client.initialize()
            raw = {q.text: client.search(q.text) for q in qset.queries}
            if args.record:
                _write_json(args.record, raw, "recording")
            source = "live"
        else:
            raw = load_replay(args.replay)
            source = f"replay:{os.path.basename(args.replay)}"

        report = {
            "scored_at": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
            "source": source, "set_version": qset.version, "set_sha256": qset.sha256, "k": qset.k,
            **score(qset, raw),
        }
        if args.out:
            _write_json(args.out, report, "report")
        _print_report(report)

        if control_failed(report["summary"], qset):
            print("FAIL: the negative control scored above its ceiling; a hit cannot be told from chance.")
            return EXIT_CANNOT_FAIL
        if not args.compare:
            return EXIT_OK
        baseline = _read_json(args.compare, "baseline")
        passed, reasons = compare(report, baseline, qset)
        for line in reasons:
            print(f"  {line}")
        print("BAR: PASS" if passed else "BAR: FAIL")
        return EXIT_OK if passed else EXIT_BAR_FAILED
    except EvalError as e:
        print(f"recall_eval: {e}", file=sys.stderr)
        return EXIT_BAD_INPUT


if __name__ == "__main__":
    sys.exit(main())
