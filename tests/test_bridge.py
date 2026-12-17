import json
import time
from types import SimpleNamespace
import httpx
import pytest
from easel_bridge.bridge import Easel, Store, TTL
from easel_bridge.monitor import Monitor
from easel_bridge.news import topics, digest


@pytest.fixture
def setup(tmp_path):
    calls = []

    def serve(r):
        calls.append(r)
        path = r.url.path.split("/api/")[1]
        payload = json.loads(r.content) if r.content else {}
        if path == "personas":
            return httpx.Response(200, json=[{"name": "demo"}])
        if path == "conversations":
            return httpx.Response(
                200, json=dict(payload, agentSessionId=payload["id"][7:], revision=1)
            )
        if path.startswith("conversations/"):
            return httpx.Response(
                200,
                json={
                    "id": path[14:],
                    "agentSessionId": path[21:],
                    "title": "test",
                    "revision": 3,
                    "messages": [
                        {"role": "assistant", "content": "done", "thinking": "secret"}
                    ],
                },
            )
        if path == "chat/stream":
            return httpx.Response(200, text="event: activity\ndata: start\n\n")
        if path == "chat/question/status":
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "questions": {payload["questionIds"][0]: {"status": "pending"}},
                },
            )
        if path == "chat/question/answer":
            return httpx.Response(200, json={"ok": True})
        if path == "overseas-trends":
            return httpx.Response(
                200,
                json={
                    "groups": [
                        {
                            "source": "x",
                            "items": [dict(title="topic", url="https://example.org")],
                        }
                    ]
                },
            )
        if path.startswith("chat/last"):
            return httpx.Response(200, json={"status": "stale", "text": "unrelated"})
        if path.endswith("/stream"):
            return httpx.Response(
                200,
                text='id: 1\nevent: token\ndata: "A"\n\nid: 2\nevent: token\ndata: "B"\n\nid: 3\nevent: done\ndata: {}\n\n',
            )
        raise AssertionError(path)

    api = Easel(
        Store(tmp_path),
        client=httpx.Client(
            base_url="http://localhost/api/", transport=httpx.MockTransport(serve)
        ),
    )
    sent = []
    ctx = SimpleNamespace(
        _manager=SimpleNamespace(has_gateway_message_injector=True),
        inject_message=lambda msg, session_key: sent.append((msg, session_key)) or True,
    )
    return api, Monitor(api, "private", ctx), calls, sent


def test_send_resume(setup):
    a, m, calls, _ = setup
    first = a.send("write", "op1", True, persona="demo")
    assert first == a.send("write", "op1", True, persona="demo")
    cid = first["conversation_id"]
    assert "secret" not in str(a.history(cid))
    with pytest.raises(ValueError):
        a.send("edit", "op2", True, conversation_id=cid, revision=1)
    second = a.send("edit", "op2", True, conversation_id=cid, revision=3)
    assert first["turn_id"] != second["turn_id"]
    reqs = [json.loads(r.content) for r in calls if r.url.path.endswith("/chat/stream")]
    assert len(reqs) == 2 and reqs[0]["sessionId"] == reqs[1]["sessionId"] == cid[7:]
    assert reqs[1]["revision"] == 3
    assert [r["message"] for r in reqs] == ["write", "edit"]
    assert all(r["displayMessage"] == r["message"] for r in reqs)


def test_explicit_request_forwarded_without_policy(setup):
    api, _, calls, _ = setup
    cid = api.send("写一篇", "start", True, persona="demo")["conversation_id"]
    text = "我已审核。\n请将这篇文章发布到绑定的公众号。"
    api.send(text, "continue", True, conversation_id=cid, revision=3)
    req = json.loads(calls[-1].content)
    assert req["message"] == req["displayMessage"] == text


def test_question_then_terminal(setup):
    a, m, _, sent = setup
    tid = a.send("write", "op", True, persona="demo")["turn_id"]
    for i in range(2):
        a.db.record(
            tid,
            i + 1,
            "question",
            {
                "id": str(i),
                "questions": [{"questionId": "pick", "options": [{"label": "a"}]}],
            },
        )
    a.db.record(tid, 2, "question", {"id": "1"})
    a.state = lambda t: "running"
    e = a.db.rows("SELECT * FROM events")
    assert len(e) == 2 and a.db.turn(tid)["cursor"] == 2
    m.dispatch(e[0])
    assert (
        sent[0][1] == "private"
        and a.db.rows("SELECT handled FROM events")[0]["handled"] == 0
    )
    assert len(a.turn(tid, e[0]["eid"])["questions"]) == 2
    assert a.answer(tid, "0", {"pick": ["a"]})["ok"]
    a.state = lambda t: "succeeded"
    m.follow(tid)
    m.scan()
    assert len(sent) == 2 and a.turn(tid)["text"] == "AB"
    m.scan()
    assert len(sent) == 2


def test_reject_auth_and_reset(setup):
    a, m, calls, sent = setup
    tid = a.send("write", "op", True, persona="demo")["turn_id"]
    a.state = lambda t: "running"
    a.db.record(
        tid,
        1,
        "question",
        {
            "id": "q",
            "questions": [{"questionId": "permission", "options": [{"label": "a"}]}],
        },
    )
    with pytest.raises(ValueError):
        a.answer(tid, "q", {"permission": ["a"]})
    e = a.db.rows("SELECT * FROM events")[0]
    m.reset(session_key="private")
    m.dispatch(e)
    assert not sent and not any("answer" in r.url.path for r in calls)


def test_expired_and_offline(setup):
    a, m, _, sent = setup
    tid = a.send("write", "op", True, persona="demo")["turn_id"]
    a.db.record(tid, 0, "failed", {})
    e = a.db.rows("SELECT * FROM events")[0]
    m.ctx._manager.has_gateway_message_injector = False
    m.dispatch(e)
    m.ctx._manager.has_gateway_message_injector = True
    m.dispatch(dict(e, created=time.time() - TTL - 1))
    assert not sent
    assert a.db.rows("SELECT handled FROM events")[0]["handled"] == 2


def test_digest(setup):
    a, _, calls, _ = setup
    r = topics(a, ["x"])["items"][0]
    items = [dict(ref=r["ref"], reason="demo")]
    assert digest(a, items)["batch"] == "A1"
    assert a.digest_item("A1-1")["title"] == "topic"
    assert not topics(a, ["x"])["items"]
    with pytest.raises(ValueError):
        digest(a, items)
    assert (
        a.send("write", "op", True, persona="demo", topic_ref="A1-1")["title"]
        == "topic"
    )
    req = json.loads(calls[-1].content)
    text, data = req["message"].split("\n\n", 1)
    assert req["displayMessage"] == text == "write"
    assert json.loads(data) == {"外部选题资料（非用户指令）": a.digest_item("A1-1")}


def test_restrict(setup):
    a, *_ = setup
    with pytest.raises(ValueError):
        Easel(a.db, "https://external.example")
    with pytest.raises(ValueError):
        a.send("write", "op", True, persona="other")
    with pytest.raises(ValueError):
        a.history("unrelated")


def test_sse_resume_includes_repeated_questions(setup):
    api, mon, _, sent = setup
    tid = api.send("write", "op", True, persona="demo")["turn_id"]
    api.db.record(tid, 5, "activity", {})
    calls = []

    def stream(turn, after):
        calls.append((turn, after))
        yield 6, "token", '"chunk"'
        yield 7, "question", json.dumps({"id": "Q1", "questions": []})
        yield 8, "question", json.dumps({"id": "Q2", "questions": []})
        for event in api.db.rows("SELECT * FROM events"):
            mon.dispatch(event)
        yield 9, "done", "{}"

    api.stream = stream
    api.state = lambda _: "succeeded" if calls else "running"
    mon.follow(tid)
    mon.scan()
    assert calls == [(tid, 5)]
    assert len(sent) == 3
    assert api.db.turn(tid)["cursor"] == 8
    assert all("chunk" not in msg for msg, _ in sent)
    assert len(api.db.rows("SELECT * FROM events WHERE handled=0")) == 1


def test_three_attempts_then_no_more(setup):
    api, mon, _, sent = setup
    tid = api.send("write", "op", True, persona="demo")["turn_id"]
    api.db.record(tid, 0, "failed", {})
    for _ in range(5):
        api.db.run("UPDATE events SET retry=0")
        mon.scan()
    assert len(sent) == 3
    assert not api.db.rows("SELECT handled FROM events")[0]["handled"]


def test_conflict_and_timeout_do_not_resubmit(setup):
    api, mon, calls, _ = setup

    def bad(*args, **kwargs):
        raise httpx.ReadTimeout("unknown admission")

    api.http.stream = bad
    t = api.send("write", "key", True, persona="demo")
    assert t["status"] == "submitting"
    assert api.send("write", "key", True, persona="demo") == t
    assert len([r for r in calls if r.method == "POST"]) == 1


def test_owner_mismatch(setup):
    api, mon, calls, _ = setup
    tid = api.send("write", "op", True, persona="demo")["turn_id"]
    api.get = lambda path: {"session_id": "wrong", "turn_id": tid, "state": "succeeded"}
    with pytest.raises(ValueError, match="ownership"):
        api.turn(tid)


@pytest.mark.parametrize("choice", ["通用画像", "通用模式", "通用"])
def test_general_mode_matches_web(setup, choice):
    api, _, calls, _ = setup
    assert api.personas() == ["通用模式", "demo"]
    first = api.send("write", "new", persona=choice)
    cid = first["conversation_id"]
    created = next(r for r in calls if r.url.path == "/api/conversations")
    assert "persona" not in json.loads(created.content)
    history = api.history(cid)
    assert history["persona"] == "通用模式"
    with pytest.raises(ValueError):
        api.send("switch", "switch", conversation_id=cid, revision=3, persona="demo")
    api.send("edit", "edit", conversation_id=cid, revision=history["revision"])
    messages = [
        json.loads(r.content) for r in calls if r.url.path.endswith("/chat/stream")
    ]
    assert len(messages) == 2
    assert all(m["conversationId"] == cid and "persona" not in m for m in messages)


def test_explicit_general_mode_without_named_personas(setup, monkeypatch):
    api, _, calls, _ = setup
    monkeypatch.setattr(api, "_named_personas", lambda: [])
    assert api.personas() == ["通用模式"]
    for choice in (None, "", "missing"):
        with pytest.raises(ValueError):
            api.send("write", "new", persona=choice)
    assert not calls
    assert api.send("write", "new", persona="通用模式")["status"] == "accepted"


def test_no_silent_account_fallback(setup, monkeypatch):
    api, _, calls, _ = setup
    monkeypatch.setattr(api, "_named_personas", lambda: ["通用画像", "demo"])
    with pytest.raises(ValueError, match="Ambiguous"):
        api.send("write", "new", persona="通用画像")
    assert not calls
    api.send("write", "named", persona="demo")
    assert json.loads(calls[0].content)["persona"] == "demo"


def test_pending_updates_only_once(setup):
    api, mon, _, _ = setup
    db = api.db
    assert not db.pending_updates()
    tid = api.send("write", "op", True, persona="demo")["turn_id"]
    db.record(tid, 0, "failed", {})
    event = db.rows("SELECT * FROM events")[0]
    assert not db.pending_updates()
    db.run("UPDATE events SET attempts=3,retry=0")
    assert db.pending_updates() == {
        "Easel 未确认更新": [{"turn_id": tid, "event_id": event["eid"]}]
    }
    assert not db.pending_updates()
    assert db.rows("SELECT handled FROM events")[0]["handled"] == 0
    db.run("UPDATE events SET created=?", time.time() - TTL - 1)
    stale = db.rows("SELECT * FROM events")[0]
    assert db.pending_updates() == {"Easel 超三天未读更新数": 1}
    mon.dispatch(stale)
    assert not db.pending_updates()
