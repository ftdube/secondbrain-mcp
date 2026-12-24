import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import ClassVar

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "scripts"))

import recall_eval as rv

import server  # the parser must read what server.search really prints

N = 10
TOKENS = {7, 8, 9}  # exact-identifier queries


def _set_toml(k: int = 5, version: str = "test-1") -> str:
    lines = [f'version = "{version}"', f"k = {k}", 'index_noise = ["_map.md"]',
             "[bar]", "min_gain_queries = 3", 'token_guardrail = "no_loss"']
    for i in range(N):
        kind = "token" if i in TOKENS else "nl"
        lines += ["[[queries]]", f'id = "q{i}"', f'kind = "{kind}"', 'source = "drafted"',
                  f'query = "question {i}"', f'gold = [{{ path = "n{i}.md", headings = ["H{i}"] }}]']
    return "\n".join(lines) + "\n"


def _replay(hits: set[int], everything: bool = False) -> dict:
    out = {}
    for i in range(N):
        if everything:
            out[f"question {i}"] = [[f"n{j}.md", f"H{j}"] for j in range(N)]
        else:
            filler = [["_map.md", "Map"], ["filler.md", "Other"]]
            out[f"question {i}"] = ([[f"n{i}.md", f"H{i}"]] if i in hits else []) + filler
    return out


@pytest.fixture
def files(tmp_path):
    def write(name: str, content) -> str:
        p = tmp_path / name
        p.write_text(content if isinstance(content, str) else json.dumps(content))
        return str(p)
    return write


def _run(*argv: str) -> int:
    return rv.main(list(argv))


# BRD: §14 search quality gate
def test_parser_reads_server_search_output(tmp_path, monkeypatch):
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "a.md").write_text("# Alpha\n\nkiwi orchard notes\n\n## Beta\n\nkiwi harvest")
    (vault / "b.md").write_text("# Gamma\n\nkiwi")
    db = tmp_path / "index.db"
    server.build_index(vault, db)
    monkeypatch.setattr(server, "DB_PATH", db)
    results = rv.parse_results(server.search("kiwi harvest"))
    assert results[0] == rv.Result("a.md", "Beta")
    assert {r.path for r in results} >= {"a.md", "b.md"}  # partial-match fill is parsed too


# BRD: §14
def test_snippet_text_is_never_read_as_a_result():
    raw = "**a.md** — A\nsee **b.md** — B\n\n**c.md** — C\nbody"
    assert [r.path for r in rv.parse_results(raw)] == ["a.md", "c.md"]


# BRD: §14
def test_scores_hits_and_control(files, tmp_path, capsys):
    out = tmp_path / "r.json"
    assert _run("--set", files("s.toml", _set_toml()), "--replay", files("r.json.in", _replay(set(range(7)))),
                "--out", str(out)) == rv.EXIT_OK
    s = json.loads(out.read_text())["summary"]
    assert (s["hits"], s["token_hits"], s["control_hits"]) == (7, 0, 0)
    assert "MISS q9" in capsys.readouterr().out


# BRD: §14 (an empty index must fail loudly, never score 0)
def test_empty_index_is_bad_input(files):
    empty = {f"question {i}": "No results." for i in range(N)}
    assert _run("--set", files("s.toml", _set_toml()), "--replay", files("r.json", empty)) == rv.EXIT_BAD_INPUT


# BRD: §14
def test_changed_output_format_is_bad_input(files):
    changed = {f"question {i}": f"n{i}.md :: H{i}\nbody" for i in range(N)}
    assert _run("--set", files("s.toml", _set_toml()), "--replay", files("r.json", changed)) == rv.EXIT_BAD_INPUT


# BRD: §14 (a search that returns everything cannot fail the check)
def test_return_everything_trips_the_control(files):
    assert _run("--set", files("s.toml", _set_toml(k=N)),
                "--replay", files("r.json", _replay(set(), everything=True))) == rv.EXIT_CANNOT_FAIL


@pytest.fixture
def baseline(files, tmp_path):
    set_path = files("s.toml", _set_toml())
    base = tmp_path / "base.json"
    assert _run("--set", set_path, "--replay", files("b.json", _replay({0, 1, 2, 3, 8, 9})),
                "--out", str(base)) == rv.EXIT_OK
    return set_path, str(base)


# BRD: §14 (Phase 1b is accepted only on a gain over the baseline)
@pytest.mark.parametrize("hits,expected", [
    ({0, 1, 2, 3, 8, 9}, rv.EXIT_BAR_FAILED),              # no gain
    ({0, 1, 2, 3, 4, 5, 8, 9}, rv.EXIT_BAR_FAILED),        # +2: under the bar
    ({0, 1, 2, 3, 4, 5, 6, 8, 9}, rv.EXIT_OK),             # +3: passes
    ({0, 1, 2, 3, 4, 5, 6, 7, 8}, rv.EXIT_BAR_FAILED),     # +3, but token q9 lost while q7 gained
])
def test_bar(baseline, files, hits, expected):
    set_path, base = baseline
    assert _run("--set", set_path, "--replay", files("c.json", _replay(hits)), "--compare", base) == expected


# BRD: §14 (the set is frozen before it is scored)
def test_edited_set_refuses_to_compare(baseline, files, capsys):
    _, base = baseline
    edited = files("edited.toml", _set_toml(version="test-2"))
    assert _run("--set", edited, "--replay", files("c.json", _replay(set(range(9)))),
                "--compare", base) == rv.EXIT_BAD_INPUT
    assert "not frozen" in capsys.readouterr().err


# BRD: §14
@pytest.mark.parametrize("toml,msg", [
    ('[[queries]]\nid = "a"\nquery = "x"\ngold = [{ path = "a.md" }]\n', "min_gain_queries"),
    ('[bar]\nmin_gain_queries = 3\n[[queries]]\nid = "a"\nquery = "x"\ngold = []\n', "no gold"),
    ('queries = [1]\n[bar]\nmin_gain_queries = 3\n', "not a table"),
    ('bar = []\n', "bar must be a table"),
    ('[bar]\nmin_gain_queries = true\n', "min_gain_queries"),
    ('k = true\n[bar]\nmin_gain_queries = 3\n', "k must be"),
    ('index_noise = 5\n[bar]\nmin_gain_queries = 3\n', "index_noise"),
    ('index_noise = "_map.md"\n[bar]\nmin_gain_queries = 3\n', "index_noise"),
    ('[bar]\nmin_gain_queries = 3\ncontrol_ceiling = 1\n', "control_ceiling"),
    ('[bar]\nmin_gain_queries = 3\nmax_empty_share = 1.0\n', "max_empty_share"),
    ('[bar]\nmin_gain_queries = 3\n[[queries]]\nid = "a"\nkind = "tokne"\nquery = "x"\n'
     + 'gold = [{ path = "a.md" }]\n', "kind"),
    ('[bar]\nmin_gain_queries = 3\n[[queries]]\nid = "a"\nquery = "x"\ngold = [{ path = "a.md" }]\n'
     + '[[queries]]\nid = "a"\nquery = "y"\ngold = [{ path = "a.md" }]\n', "duplicates"),
])
def test_invalid_set(files, toml, msg):
    with pytest.raises(rv.EvalError, match=msg):
        rv.load_set(files("bad.toml", toml))


class _FakeMcp(BaseHTTPRequestHandler):
    seen_auth: ClassVar[list[str]] = []

    def do_POST(self):
        msg = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        _FakeMcp.seen_auth.append(self.headers.get("Authorization", ""))
        if "id" not in msg:
            self.send_response(202)
            self.end_headers()
            return
        if msg["method"] == "initialize":
            result = {"protocolVersion": "2025-06-18", "capabilities": {}, "serverInfo": {"name": "fake"}}
        else:
            q = msg["params"]["arguments"]["query"]
            result = {"content": [{"type": "text", "text": f"**n{q[-1]}.md** — H{q[-1]}\nsnippet"}]}
        body = f"event: message\ndata: {json.dumps({'jsonrpc': '2.0', 'id': msg['id'], 'result': result})}\n\n"
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Mcp-Session-Id", "s1")
        self.end_headers()
        self.wfile.write(body.encode())

    def log_message(self, *args):
        pass


# BRD: §14
def test_live_transport_over_sse(files, tmp_path, monkeypatch):
    srv = HTTPServer(("127.0.0.1", 0), _FakeMcp)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setenv("SECONDBRAIN_MCP_TOKEN", "t0k")
    out = tmp_path / "r.json"
    try:
        code = _run("--set", files("s.toml", _set_toml()),
                    "--endpoint", f"http://127.0.0.1:{srv.server_port}/mcp", "--out", str(out))
    finally:
        srv.shutdown()
    assert code == rv.EXIT_OK
    assert json.loads(out.read_text())["summary"]["hits"] == N
    assert set(_FakeMcp.seen_auth) == {"Bearer t0k"}


# BRD: §14 (the bearer token never goes in cleartext to a remote host)
@pytest.mark.parametrize("endpoint", [
    "http://mcp.example.com/mcp", "http://localhost.example.com/mcp", "http://localhost@example.com/mcp",
    "ftp://localhost/mcp", "https:///mcp",
])
def test_endpoint_rejects_cleartext_to_remote_hosts(endpoint):
    with pytest.raises(rv.EvalError, match="https"):
        rv.McpClient(endpoint, None)


@pytest.mark.parametrize("endpoint", ["https://mcp.example.com/mcp", "http://localhost:8000/mcp",
                                      "http://127.0.0.1:8000/mcp", "http://[::1]:8000/mcp"])
def test_endpoint_accepts_https_and_loopback(endpoint):
    rv.McpClient(endpoint, None)


# BRD: §14 (a baseline that cannot fail is no reference)
def test_baseline_that_failed_its_control_is_refused(files, tmp_path, capsys):
    set_path = files("s.toml", _set_toml(k=N))
    base = tmp_path / "base.json"
    assert _run("--set", set_path, "--replay", files("b.json", _replay(set(), everything=True)),
                "--out", str(base)) == rv.EXIT_CANNOT_FAIL
    assert _run("--set", set_path, "--replay", files("c.json", _replay(set(range(N)))),
                "--compare", str(base)) == rv.EXIT_BAD_INPUT
    assert "negative control" in capsys.readouterr().err


# BRD: §14 (two questions answered by one note are not chance agreement)
def test_control_skips_questions_sharing_a_gold_note(files):
    golds = ["n0", "n0", "n2", "n3"]
    toml = "[bar]\nmin_gain_queries = 3\n" + "".join(
        f'[[queries]]\nid = "q{i}"\nquery = "question {i}"\ngold = [{{ path = "{g}.md" }}]\n'
        for i, g in enumerate(golds))
    replay = {f"question {i}": [[f"{g}.md", "H"], ["filler.md", "Other"]] for i, g in enumerate(golds)}
    assert _run("--set", files("s.toml", toml), "--replay", files("r.json", replay)) == rv.EXIT_OK


# BRD: §14
@pytest.mark.parametrize("report", [{}, [], {"set_sha256": "x", "summary": {}, "rows": []}])
def test_malformed_baseline_is_bad_input(files, report):
    replay = _replay(set(range(7)))
    assert _run("--set", files("s.toml", _set_toml()), "--replay", files("r.json", replay),
                "--compare", files("b.json", report)) == rv.EXIT_BAD_INPUT


# BRD: §14 (a YAML set scores like its TOML twin, and multi counts apart from nl and token)
def test_yaml_set_with_multi_kind(files, tmp_path):
    yml = "bar:\n  min_gain_queries: 3\nqueries:\n" + "".join(
        f"  - id: q{i}\n    kind: {'multi' if i == 0 else 'token' if i in TOKENS else 'nl'}\n"
        f"    query: question {i}\n    gold: [{{path: n{i}.md, headings: [H{i}]}}]\n" for i in range(N))
    out = tmp_path / "r.json"
    assert _run("--set", files("s.yaml", yml), "--replay", files("r.json.in", _replay({0, 1, 8})),
                "--out", str(out)) == rv.EXIT_OK
    by_kind = json.loads(out.read_text())["summary"]["by_kind"]
    assert by_kind == {"nl": {"queries": 6, "hits": 1}, "multi": {"queries": 1, "hits": 1},
                       "token": {"queries": 3, "hits": 1}}


# BRD: §14 (the set owns the thresholds; a baseline's summary cannot relax them)
def test_baseline_cannot_relax_the_frozen_ceiling(files, tmp_path):
    set_path = files("s.toml", _set_toml(k=N))
    base = tmp_path / "base.json"
    assert _run("--set", set_path, "--replay", files("b.json", _replay(set(), everything=True)),
                "--out", str(base)) == rv.EXIT_CANNOT_FAIL
    report = json.loads(base.read_text())
    report["summary"]["control_ceiling"] = 1.0
    report["summary"]["control_recall_at_k"] = 0.0
    base.write_text(json.dumps(report))
    assert _run("--set", set_path, "--replay", files("c.json", _replay(set(range(N)))),
                "--compare", str(base)) == rv.EXIT_BAD_INPUT


# BRD: §14
def test_baseline_with_other_queries_is_bad_input(baseline, files):
    set_path, base = baseline
    report = json.loads(Path(base).read_text())
    report["rows"] = report["rows"][:-1]
    assert _run("--set", set_path, "--replay", files("c.json", _replay(set(range(N)))),
                "--compare", files("b2.json", report)) == rv.EXIT_BAD_INPUT


# BRD: §14 (a rate just above the ceiling must not round down to it)
def test_control_decision_is_not_rounded():
    qset = rv.QuerySet("x", "v", 5, 3, 0.33332, 0.5, "no_loss", (), ())
    assert rv.control_failed({"control_hits": 1, "control_pairs": 3}, qset)


class _Redirect(BaseHTTPRequestHandler):
    target = ""
    seen_auth: ClassVar[list] = []

    def do_POST(self):
        self.send_response(302)
        self.send_header("Location", self.target)
        self.end_headers()

    def do_GET(self):
        self.seen_auth.append(self.headers.get("Authorization"))
        self.send_response(200)
        self.end_headers()

    def log_message(self, *args):
        pass


# BRD: §14 (a redirect must not carry the bearer token to another host)
def test_redirect_is_refused_and_token_stays_put(files, monkeypatch):
    srv = HTTPServer(("127.0.0.1", 0), _Redirect)
    _Redirect.target = f"http://127.0.0.1:{srv.server_port}/elsewhere"
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setenv("SECONDBRAIN_MCP_TOKEN", "t0k")
    try:
        code = _run("--set", files("s.toml", _set_toml()), "--endpoint", f"http://127.0.0.1:{srv.server_port}/mcp")
    finally:
        srv.shutdown()
    assert code == rv.EXIT_BAD_INPUT
    assert _Redirect.seen_auth == []


# BRD: §14 (exit 1 means only that the bar failed)
def test_unwritable_out_is_bad_input(files, tmp_path):
    code = _run("--set", files("s.toml", _set_toml()), "--replay", files("r.json", _replay(set(range(N)))),
                "--out", str(tmp_path / "missing" / "r.json"))
    assert code == rv.EXIT_BAD_INPUT


# BRD: §14 (a bold lead line in a note's snippet is not a result)
def test_bold_lead_line_in_a_snippet_is_not_a_result(tmp_path, monkeypatch):
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "a.md").write_text("# Alpha\n\nkiwi orchard\n\n**Tip** — water the kiwi weekly")
    db = tmp_path / "index.db"
    server.build_index(vault, db)
    monkeypatch.setattr(server, "DB_PATH", db)
    assert [r.path for r in rv.parse_results(server.search("kiwi"))] == ["a.md"]


# BRD: §14 (reports name private questions and notes)
@pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes")
def test_report_is_private_to_its_owner(files, tmp_path):
    out = tmp_path / "r.json"
    out.write_text("{}")
    out.chmod(0o644)
    _run("--set", files("s.toml", _set_toml()), "--replay", files("r.json", _replay(set(range(N)))),
         "--out", str(out))
    assert out.stat().st_mode & 0o777 == 0o600


# BRD: §14 (a malformed server reply is bad input, never a traceback)
@pytest.mark.parametrize("result", [[], {"content": [1]}, {"content": "x"}, {"content": [{"type": "text", "text": 5}]}])
def test_malformed_tool_result_is_bad_input(result):
    with pytest.raises(rv.EvalError, match="malformed"):
        rv._tool_text(result)


# BRD: §14 (a malformed endpoint is bad input, never a traceback)
@pytest.mark.parametrize("endpoint", ["http://[::1/mcp", "https://host:abc/mcp", "https://host:99999/mcp"])
def test_malformed_endpoint_is_bad_input(endpoint):
    with pytest.raises(rv.EvalError, match="endpoint"):
        rv.McpClient(endpoint, None)


# BRD: §14 (a reply that is not a JSON-RPC object is bad input)
@pytest.mark.parametrize("body", ["[1]", "5", '"x"'])
def test_non_object_reply_is_bad_input(body):
    with pytest.raises(rv.EvalError, match="JSON-RPC"):
        rv._decode_body(body, "application/json")


def test_non_object_result_is_bad_input(monkeypatch):
    client = rv.McpClient("https://mcp.example.com/mcp", None)
    monkeypatch.setattr(client, "_post", lambda payload: {"jsonrpc": "2.0", "id": payload["id"], "result": 5})
    with pytest.raises(rv.EvalError, match="malformed"):
        client.initialize()


# BRD: §14 (note paths are case-sensitive on the server, headings are not)
def test_path_match_is_case_sensitive():
    gold = (rv.Gold("Notes/a.md", ("Heading",)),)
    assert rv.hit_rank([rv.Result("notes/A.md", "Heading")], gold, 5) is None
    assert rv.hit_rank([rv.Result("Notes/a.md", " heading ")], gold, 5) == 1


class _Resp:
    def __init__(self, body: str) -> None:
        self.headers = {"Content-Type": "application/json"}
        self._body = body.encode()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self) -> bytes:
        return self._body


# BRD: §14 (a stateless server sends no session id, and still needs the protocol version)
def test_protocol_version_is_sent_after_initialize_without_a_session(monkeypatch):
    sent = []

    class Opener:
        def open(self, req, timeout):
            sent.append((json.loads(req.data)["method"], req.get_header("Mcp-protocol-version")))
            msg = json.loads(req.data)
            if "id" not in msg:
                return _Resp("")
            result = ({"protocolVersion": "2025-06-18"} if msg["method"] == "initialize"
                      else {"content": [{"type": "text", "text": "**a.md** — A\nx"}]})
            return _Resp(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": result}))

    monkeypatch.setattr(rv, "_OPENER", Opener())
    client = rv.McpClient("https://mcp.example.com/mcp", None)
    client.initialize()
    client.search("q")
    assert sent == [("initialize", None), ("notifications/initialized", "2025-06-18"),
                    ("tools/call", "2025-06-18")]


# BRD: §14 (a text block without text is a malformed reply, not an empty result)
def test_text_block_without_text_is_bad_input():
    with pytest.raises(rv.EvalError, match="malformed"):
        rv._tool_text({"content": [{"type": "text"}]})


# BRD: §14 (a malformed initialize reply is bad input, never a traceback)
def test_non_string_protocol_version_is_bad_input(monkeypatch):
    client = rv.McpClient("https://mcp.example.com/mcp", None)
    monkeypatch.setattr(client, "_post", lambda payload: {"jsonrpc": "2.0", "id": payload.get("id"),
                                                          "result": {"protocolVersion": 5}})
    with pytest.raises(rv.EvalError, match="protocol version"):
        client.initialize()
