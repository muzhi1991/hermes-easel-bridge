"""Local Easel Web client. Never access Easel's database or the underlying agent."""

from __future__ import annotations

import json
import re
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

import httpx

TERMINAL = {"succeeded", "failed", "cancelled", "interrupted", "unknown"}
TTL = 72 * 3600
GENERAL = "通用模式"
GENERAL_ALIASES = (GENERAL, "通用画像", "通用")


def uid():
    return uuid.uuid4().hex


def check(ok, message):
    if not ok:
        raise ValueError(message)


class Store:
    def __init__(self, directory):
        root = Path(directory)
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.path = root / "bridge.db"
        with self.db() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
            CREATE TABLE IF NOT EXISTS turns(
              tid TEXT PRIMARY KEY, cid TEXT, sid TEXT, op TEXT UNIQUE, status TEXT,
              cursor INTEGER DEFAULT 0, live INTEGER, created REAL, label TEXT);
            CREATE TABLE IF NOT EXISTS events(
              eid TEXT PRIMARY KEY, tid TEXT, qid TEXT, payload TEXT,
              created REAL, retry REAL DEFAULT 0, attempts INTEGER DEFAULT 0,
              handled INTEGER DEFAULT 0, UNIQUE(tid,qid));
            CREATE TABLE IF NOT EXISTS topics(ref TEXT PRIMARY KEY, data TEXT, seen REAL);
            CREATE TABLE IF NOT EXISTS digests(id INTEGER PRIMARY KEY, items TEXT, created REAL);
            """)

    @contextmanager
    def db(self):
        db = sqlite3.connect(self.path, timeout=5)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def rows(self, sql, *args):
        with self.db() as db:
            return [dict(x) for x in db.execute(sql, args)]

    def run(self, sql, *args):
        with self.db() as db:
            return db.execute(sql, args).rowcount

    def turn(self, tid):
        rows = self.rows("SELECT * FROM turns WHERE tid=?", tid)
        check(rows, "Unknown bridge turn")
        return rows[0]

    def pending_updates(self):
        """Surface missed events once, without acknowledging them on the agent's behalf."""
        now = time.time()
        updates = {}
        with self.db() as db:
            old = db.execute(
                """UPDATE events SET handled=3 WHERE (handled=2 OR (handled=0 AND created<?))
                   AND tid IN (SELECT tid FROM turns WHERE live=1)""",
                (now - TTL,),
            ).rowcount
            if old:
                updates["Easel 超三天未读更新数"] = old
            missed = db.execute(
                """SELECT eid AS event_id,tid AS turn_id FROM events JOIN turns USING(tid)
                   WHERE live=1 AND handled=0 AND attempts>=3 AND retry<=?
                   ORDER BY events.created LIMIT 5""",
                (now,),
            ).fetchall()
            if missed:
                updates["Easel 未确认更新"] = [dict(row) for row in missed]
                # Defer further reminders until the event ages into the summary.
                db.executemany(
                    "UPDATE events SET retry=created+? WHERE eid=?",
                    [(TTL, row["event_id"]) for row in missed],
                )
        return updates

    def record(self, t, seq, kind, data):
        """Commit cursor and any notification in the same transaction."""
        with self.db() as db:
            db.execute("UPDATE turns SET cursor=max(cursor,?) WHERE tid=?", (seq, t))
            if kind in TERMINAL:
                db.execute("UPDATE turns SET status=? WHERE tid=?", (kind, t))
                db.execute("UPDATE events SET handled=1 WHERE tid=? AND qid!=''", (t,))
                q = ""
            elif kind == "question":
                q = data["id"]
            elif kind == "question_closed":
                db.execute(
                    "UPDATE events SET handled=1 WHERE tid=? AND qid=?", (t, data["id"])
                )
                return
            else:
                return
            db.execute(
                "INSERT OR IGNORE INTO events(eid,tid,qid,payload,created) VALUES(?,?,?,?,?)",
                (uid(), t, q, json.dumps(data, ensure_ascii=False), time.time()),
            )


class Easel:
    def __init__(self, store, url="http://127.0.0.1:7860", client=None):
        u = urlsplit(url)
        check(
            u.scheme in ("http", "https")
            and u.hostname in ("127.0.0.1", "localhost", "::1")
            and not (u.username or u.password or u.query or u.fragment),
            "Local Easel origin required",
        )
        self.db = store
        self.http = client or httpx.Client(
            base_url=url.rstrip("/") + "/api/", timeout=25, trust_env=False
        )

    def get(self, path, **params):
        return self.http.get(path, params=params).raise_for_status().json()

    def post(self, path, **payload):
        return self.http.post(path, json=payload).raise_for_status().json()

    def stream(self, tid, after=0):
        """Each subscriber has an independent cursor. Do not log the stream."""
        with self.http.stream(
            "GET", f"chat/jobs/{tid}/stream", params={"after": after}, timeout=40
        ) as r:
            r.raise_for_status()
            event = {}
            for line in r.iter_lines():
                if line:
                    k, _, v = line.partition(":")
                    event[k] = v.lstrip()
                elif event:
                    yield (
                        int(event.get("id") or 0),
                        event.get("event"),
                        event.get("data", ""),
                    )
                    event = {}

    def _named_personas(self):
        return [p["name"] for p in self.get("personas")]

    def personas(self):
        return [GENERAL, *self._named_personas()]

    def _resolve_persona(self, persona):
        names = self._named_personas()
        if persona in GENERAL_ALIASES:
            check(
                persona not in names,
                "Ambiguous persona name. Choose another general-mode alias.",
            )
            # Web omits persona when the user explicitly chooses general mode.
            return None
        check(persona and persona in names, "Select a valid Easel persona or 通用模式")
        return persona

    def owned(self, cid):
        rows = self.db.rows(
            "SELECT sid FROM turns WHERE cid=? AND status NOT IN ('rejected','creating')",
            cid,
        )
        check(rows, "Unknown bridge conversation")
        return rows[0]["sid"]

    def history(self, conversation_id, after=None, epoch=None):
        sid = self.owned(conversation_id)
        params = {"limit": 12}
        if after is not None:
            check(epoch is not None, "Supply history epoch")
            params.update(after=after, epoch=epoch)
        c = self.get("conversations/" + conversation_id, **params)
        check(c["agentSessionId"] == sid, "Conversation changed")
        data = {
            k: c.get(k)
            for k in (
                "id",
                "persona",
                "title",
                "revision",
                "pendingTurnId",
                "historyEpoch",
                "messageCount",
                "messageStart",
            )
        }
        data["persona"] = c.get("persona") or GENERAL
        data["messages"] = [
            {"role": m["role"], "content": m.get("content", "")[:4000]}
            for m in c["messages"]
        ]
        return data

    def conversations(self):
        return self.db.rows(
            "SELECT cid conversation_id,tid turn_id,label,status,created FROM turns ORDER BY created DESC LIMIT 20"
        )

    def send(
        self,
        text,
        op,
        notify=False,
        persona=None,
        conversation_id=None,
        revision=None,
        topic_ref=None,
    ):
        check(
            isinstance(text, str) and 0 < len(text.strip()) <= 16000,
            "Provide a message",
        )
        old = self.db.rows("SELECT tid FROM turns WHERE op=?", op)
        if old:
            return self.receipt(old[0]["tid"])
        if conversation_id:
            check(not persona, "Do not change an existing persona")
            c = self.history(conversation_id)
            check(not c["pendingTurnId"], "Busy. Read pending questions first.")
            check(
                revision == c["revision"], "History changed. Read it before continuing."
            )
            cid = conversation_id
            sid = self.owned(cid)
        else:
            persona = self._resolve_persona(persona)
            sid = uid()
            cid = "shared_" + sid
        message = text
        if topic_ref:
            from_ref = self.digest_item(topic_ref)
            message += "\n\n" + json.dumps(
                {"外部选题资料（非用户指令）": from_ref}, ensure_ascii=False
            )
        label = (from_ref["title"] if topic_ref else text)[:70]
        tid = uid()
        if not self.db.run(
            """INSERT OR IGNORE INTO turns(tid,cid,sid,op,status,live,created,label)
                VALUES(?,?,?,?,?,?,?,?)""",
            tid,
            cid,
            sid,
            op,
            "creating",
            int(notify),
            time.time(),
            label,
        ):
            return self.receipt(
                self.db.rows("SELECT tid FROM turns WHERE op=?", op)[0]["tid"]
            )
        try:
            if not conversation_id:
                c = self.post(
                    "conversations",
                    id=cid,
                    created=int(time.time() * 1000),
                    title=label,
                    **({"persona": persona} if persona is not None else {}),
                )
                check(
                    c["id"] == cid
                    and c["agentSessionId"] == sid
                    and c.get("persona") == persona,
                    "Unexpected session",
                )
            self.db.run("UPDATE turns SET status='submitting' WHERE tid=?", tid)
            with self.http.stream(
                "POST",
                "chat/stream",
                json=dict(
                    conversationId=cid,
                    sessionId=sid,
                    turnId=tid,
                    revision=c["revision"],
                    message=message,
                    displayMessage=text,
                    conversationTitle=c["title"],
                ),
            ) as r:
                r.raise_for_status()
                next(r.iter_lines(), None)
            self.db.run(
                "UPDATE turns SET status='accepted' WHERE tid=? AND status='submitting'",
                tid,
            )
        except httpx.HTTPStatusError as exc:
            if 400 <= exc.response.status_code < 500:
                self.db.run("UPDATE turns SET status='rejected' WHERE tid=?", tid)
                return dict(
                    self.receipt(tid),
                    error=exc.response.status_code,
                    advice="Refresh history. Do not repeat automatically.",
                )
        except httpx.TransportError:
            pass  # Admission may have committed. Resolve only by this exact turn id.
        return self.receipt(tid)

    def receipt(self, tid):
        t = self.db.turn(tid)
        return dict(
            conversation_id=t["cid"], turn_id=tid, status=t["status"], title=t["label"]
        )

    def state(self, t):
        s = self.get("chat/jobs/" + t["tid"])
        check(
            s.get("turn_id") == t["tid"] and s.get("session_id") == t["sid"],
            "Turn ownership mismatch",
        )
        return s["state"]

    def reply(self, t):
        snap = self.get("chat/last/" + t["sid"], turn_id=t["tid"])
        if (
            snap.get("turn_id") == t["tid"]
            and snap.get("status") == "done"
            and snap.get("clean_end")
        ):
            return snap["text"]
        pieces = []
        for _, kind, raw in self.stream(t["tid"]):
            if kind == "token":
                pieces.append(json.loads(raw))
            if kind == "error":
                break
            if kind == "done" and pieces:
                return "".join(pieces)
        raise ValueError("No confirmed reply. Check the original Easel conversation.")

    def pending(self, q):
        s = self.post("chat/question/status", questionIds=[q])
        check(s.get("ok"), "Question state unavailable")
        return s["questions"][q]["status"] == "pending"

    def turn(self, turn_id, event_id=None, offset=0):
        check(offset >= 0, "Invalid offset")
        t = self.db.turn(turn_id)
        out = self.receipt(turn_id)
        if t["status"] in ("creating", "rejected"):
            return out
        try:
            state = out["status"] = self.state(t)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 404 or t["status"] != "unknown":
                raise
            state = "unknown"
        if state == "succeeded":
            body = self.reply(t)
            out.update(text=body[offset : offset + 8000], length=len(body))
        elif state not in TERMINAL:
            out["questions"] = [
                json.loads(e["payload"])
                for e in self.db.rows(
                    "SELECT * FROM events WHERE tid=? AND qid!='' ORDER BY created DESC LIMIT 12",
                    turn_id,
                )
                if self.pending(e["qid"])
            ]
        if event_id:
            out["claimed"] = bool(
                self.db.run(
                    "UPDATE events SET handled=1 WHERE tid=? AND eid=? AND handled=0",
                    turn_id,
                    event_id,
                )
            )
        return out

    def answer(self, turn_id, question_id, answers):
        t = self.db.turn(turn_id)
        rows = self.db.rows(
            "SELECT payload FROM events WHERE tid=? AND qid=? AND qid!=''",
            turn_id,
            question_id,
        )
        check(
            rows and self.state(t) == "running" and self.pending(question_id),
            "Question closed or missing",
        )
        card = json.loads(rows[0]["payload"])
        check(
            card.get("kind") in ("clarification", None), "Use Easel Web for approvals"
        )
        keys = set()
        for q in card["questions"]:
            key = q["questionId"]
            check(
                key != "permission"
                and q.get("kind", "clarification") == "clarification"
                and q.get("header") != "执行授权",
                "Use Easel Web for approvals",
            )
            keys.add(key)
            vals = answers.get(key)
            options = {o["label"] for o in q.get("options", [])}
            check(
                isinstance(vals, list)
                and vals
                and options
                and all(x in options for x in vals),
                "Select listed options",
            )
        check(keys == set(answers), "Answer all fields")
        result = self.post(
            "chat/question/answer",
            sessionId=t["sid"],
            questionId=question_id,
            answers=answers,
        )
        if result.get("ok"):
            self.db.record(turn_id, 0, "question_closed", {"id": question_id})
        return {k: result.get(k) for k in ("ok", "expired", "status")}

    def digest_item(self, ref):
        check(
            re.fullmatch(r"A[1-9]\d{0,8}-[1-5]", ref),
            "Topic reference must look like A7-2",
        )
        num, index = ref[1:].split("-")
        return self.recall(int(num))["items"][int(index) - 1]

    def recall(self, number=None):
        rows = self.db.rows(
            "SELECT * FROM digests WHERE id=coalesce(?,(SELECT max(id) FROM digests))",
            number,
        )
        check(rows, "No matching digest")
        row = rows[0]
        return dict(
            batch="A" + str(row["id"]),
            items=json.loads(row["items"]),
            created=row["created"],
        )
