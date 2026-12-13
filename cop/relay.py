"""Cop's relay: runs on your machine, between your agent and its model provider.

Your agent calls this relay instead of OpenAI or Anthropic, with its own provider key. The relay:
1. sends the call to your provider directly, with your key (it never goes to Agent Cop);
2. sends the request and the provider's answer to Agent Cop's API, which runs the rules and says what to do;
3. gives your agent the answer to pass on (an action Agent Cop blocks is replaced by a note) and keeps a log here.
If Agent Cop can't be reached, your agent gets the provider's answer unchanged and the console says so.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import secrets
import time
import uuid
from pathlib import Path

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response, StreamingResponse

HOME = Path(os.environ.get("COP_HOME") or Path.home() / ".cop")
LOG = HOME / "log.jsonl"
LOG_KEEP = 2000
RETRY_AFTER = 30                                               # seconds without asking Agent Cop again after a failure
CAN = "withhold"                   # what this relay can do when Agent Cop asks (0.6.0: replace a withheld text, ask again)
WITHHELD_MAX = 2000                # withheld texts remembered
CONTINUE_MAX = 2                   # times the relay asks your provider again after Agent Cop blocked every action of an answer
HELD_AFTER = 20                    # seconds: a judgement that fails after this long was held for its owner, never let through
HERE = Path(__file__).resolve().parent
# headers of your agent that go to your provider (its key among them), never to Agent Cop
TO_PROVIDER = ("authorization", "x-api-key", "anthropic-version", "anthropic-beta", "openai-organization", "openai-project",
               "http-referer", "x-title")
PASS_THROUGH = {"models", "embeddings", "moderations"}         # sent to your provider as they are: none of them acts on the world


class Settings:
    def __init__(self, key: str = "", url: str = "", openai: str = "", anthropic: str = ""):
        saved = {}
        try:
            saved = json.loads((HOME / "config.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
        self.key = key or os.environ.get("COP_KEY") or saved.get("key", "")
        self.url = (url or os.environ.get("COP_URL") or saved.get("url") or "https://app.agent-cop.com").rstrip("/")
        self.openai = (openai or os.environ.get("COP_OPENAI_BASE") or saved.get("openai") or "https://api.openai.com/v1").rstrip("/")
        self.anthropic = (anthropic or os.environ.get("COP_ANTHROPIC_BASE") or saved.get("anthropic") or "https://api.anthropic.com").rstrip("/")


def save(s: "Settings") -> None:
    """Cop's key, Agent Cop's URL and your provider's URLs, kept for the next start (600)."""
    HOME.mkdir(parents=True, exist_ok=True)
    path = HOME / "config.json"
    path.write_text(json.dumps({"key": s.key, "url": s.url, "openai": s.openai, "anthropic": s.anthropic}), encoding="utf-8")
    try:
        path.chmod(0o600)
    except OSError:
        pass


POW_BITS = 20                     # Agent Cop asks a small proof of work for a key without an account: a second or two, once


def anonymous_key(s: "Settings") -> tuple[str, str]:
    """(key, "") or ("", why): a key without an account, for this installation. Calls are judged in Audit mode."""
    install, on = secrets.token_hex(16), time.strftime("%Y-%m-%d", time.gmtime())
    n = 0
    while int.from_bytes(hashlib.sha256(f"agent-cop:{install}:{on}:{n}".encode()).digest(), "big") >> (256 - POW_BITS):
        n += 1
    try:
        r = httpx.post(s.url + "/v1/cop/anon-key", json={"install": install, "day": on, "nonce": str(n)}, timeout=20)
    except httpx.HTTPError as exc:
        return "", f"Agent Cop can't be reached ({exc.__class__.__name__})"
    if r.status_code != 200:
        try:
            return "", r.json().get("error") or f"Agent Cop answered {r.status_code}"
        except ValueError:
            return "", f"Agent Cop answered {r.status_code}"
    return r.json().get("key", ""), ""


def write_log(entry: dict) -> None:
    HOME.mkdir(parents=True, exist_ok=True)
    with LOG.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    if LOG.stat().st_size > 4_000_000:                       # keep the last LOG_KEEP lines
        lines = LOG.read_text(encoding="utf-8").splitlines()[-LOG_KEEP:]
        LOG.write_text("\n".join(lines) + "\n", encoding="utf-8")


def read_log(n: int = 200) -> list[dict]:
    try:
        lines = LOG.read_text(encoding="utf-8").splitlines()[-n:]
    except OSError:
        return []
    out = []
    for line in reversed(lines):
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


def create_app(settings: Settings | None = None, transport: httpx.AsyncBaseTransport | None = None) -> FastAPI:
    s = settings or Settings()
    app = FastAPI(title="Cop", docs_url=None, redoc_url=None, openapi_url=None)
    client = httpx.AsyncClient(transport=transport, timeout=httpx.Timeout(600, connect=3))
    state = {"reached": None, "down_until": 0.0}               # last answer from Agent Cop: True, False, or None (no call yet)
    pending: set = set()                                       # presends on their way (kept so they finish)
    withheld: dict = {}                                        # text fingerprint -> Agent Cop's note (0.6.0), for every later call

    async def relay(request: Request, fmt: str):
        try:
            body = await request.json()
        except ValueError:
            return JSONResponse({"error": {"message": "The request body is not JSON."}}, status_code=400)
        stream = bool(body.get("stream"))
        sent = {k: v for k, v in body.items() if k not in ("stream", "stream_options")}
        sent = withhold(fmt, sent, withheld)               # a text Agent Cop withheld never reaches your provider again
        headers = {h: request.headers[h] for h in TO_PROVIDER if h in request.headers}
        url = s.openai + "/chat/completions" if fmt == "openai" else s.anthropic + "/v1/messages"
        entry = {"t": time.time(), "format": fmt, "model": body.get("model", ""), "judged": False, "rules": [], "actions": []}
        t0 = time.perf_counter()
        # Agent Cop starts reading while your provider answers (0.5.0); not for an anonymous key, judged in Audit only
        if time.time() >= state["down_until"] and not s.key.startswith("cop-anon-"):
            task = asyncio.ensure_future(presend(fmt, sent, request.headers.get("user-agent", "")))
            pending.add(task)
            task.add_done_callback(pending.discard)
        try:
            r = await client.post(url, headers=headers, json=sent)
        except httpx.HTTPError as exc:
            entry.update(error=f"provider unreachable: {exc.__class__.__name__}")
            write_log(entry)
            return JSONResponse({"error": {"message": f"Cop couldn't reach your provider: {exc.__class__.__name__}."}}, status_code=502)
        entry["ms_provider"] = round((time.perf_counter() - t0) * 1000)
        if r.status_code != 200:
            entry.update(error=f"provider answered {r.status_code}")
            write_log(entry)
            return Response(r.content, r.status_code, media_type=r.headers.get("content-type", "application/json"))
        answer = r.json()
        out = answer
        t1 = time.perf_counter()
        usage = bool((body.get("stream_options") or {}).get("include_usage"))
        if time.time() < state["down_until"]:                  # it failed a moment ago: don't make the agent wait again
            entry.update(error=state.get("down_why") or "Agent Cop unreachable: not checked")
            write_log(entry)
            return JSONResponse(answer) if not stream else StreamingResponse(iter(chunks(fmt, answer, usage)), media_type="text/event-stream")
        try:                                                   # only Cop's key goes to Agent Cop, never your provider's
            j = await client.post(s.url + "/v1/cop/judge", json={"format": fmt, "request": sent, "response": answer},
                                  headers={"Authorization": f"Bearer {s.key}", "user-agent": request.headers.get("user-agent", ""), "x-cop-can": CAN})
            if j.status_code == 200:
                d = j.json()
                out = d.get("response") or answer
                entry.update(judged=True, rules=d.get("rules", []), actions=d.get("actions", []), mode=d.get("mode"))
                if d.get("pending"):                       # 0.6.2: rules Agent Cop's second check is still reading
                    entry["pending"] = d["pending"]
                state["reached"] = True
                out = await go_on(fmt, sent, d, out, url, headers, request.headers.get("user-agent", ""), entry)
            elif j.status_code in (413, 429):              # over a limit: calls go through unchecked for a while
                entry.update(error=f"Agent Cop's limit: {_why(j)}")
                state["down_until"] = time.time() + _retry_after(j)
                state["down_why"] = "Agent Cop's limit: not checked for a while"
            else:
                entry.update(error=f"Agent Cop answered {j.status_code}")
                state["reached"] = False
                out = _held_and_lost(fmt, answer, t1, entry)
        except httpx.HTTPError as exc:
            entry.update(error=f"Agent Cop unreachable: {exc.__class__.__name__}")
            state["reached"] = False
            out = _held_and_lost(fmt, answer, t1, entry)
            if out is answer:                                  # unreachable, not a held action: a short pause without asking
                state["down_until"] = time.time() + RETRY_AFTER
                state["down_why"] = "Agent Cop unreachable: not checked"
        entry["ms_judge"] = round((time.perf_counter() - t1) * 1000)
        write_log(entry)
        if not stream:
            return JSONResponse(out)
        return StreamingResponse(iter(chunks(fmt, out, usage)), media_type="text/event-stream")

    async def presend(fmt: str, sent: dict, ua: str) -> None:
        """The agent's request goes to Agent Cop at the same time as to your provider, with Cop's key only: its checks start
        now, so judging the answer takes less time. Never in the way: a failure here changes nothing, the judge decides."""
        try:
            await client.post(s.url + "/v1/cop/presend", json={"format": fmt, "request": sent},
                              headers={"Authorization": f"Bearer {s.key}", "user-agent": ua}, timeout=5)
        except httpx.HTTPError:
            pass

    async def go_on(fmt: str, sent: dict, d: dict, out: dict, url: str, headers: dict, ua: str, entry: dict) -> dict:
        """Agent Cop blocked every action of the answer, which alone would end your agent's run. It sends back what to add:
        the relay asks your provider again (the model is told the action is not allowed) and has that answer judged too,
        so the agent carries on with the rest of its task. Anything that fails on the way keeps the blocked answer."""
        tries = 0
        while (isinstance(d.get("withhold"), dict) or isinstance(d.get("continue"), dict)) and tries < CONTINUE_MAX:
            tries += 1
            if isinstance(d.get("withhold"), dict):        # 0.6.0: a text it read carried orders: asked again without it
                withheld.update({str(k): str(v) for k, v in d["withhold"].items()})
                while len(withheld) > WITHHELD_MAX:
                    withheld.pop(next(iter(withheld)))
                sent, cont = withhold(fmt, sent, withheld), {}
            else:
                cont = d["continue"]
                sent = {**sent, "messages": list(sent.get("messages") or []) + list(cont.get("messages") or [])}
            try:
                r = await client.post(url, headers=headers, json=sent)
                if r.status_code != 200:
                    break
                answer = r.json()
                j = await client.post(s.url + "/v1/cop/judge", json={"format": fmt, "request": sent, "response": answer},
                                      headers={"Authorization": f"Bearer {s.key}", "user-agent": ua, "x-cop-can": CAN})
                if j.status_code != 200:
                    break
                d = j.json()
            except (httpx.HTTPError, ValueError):
                break
            out = _with_note(fmt, d.get("response") or answer, str(cont.get("note") or "")) if cont.get("note") else (d.get("response") or answer)
            entry.update(continued=tries, rules=entry["rules"] + d.get("rules", []), actions=entry["actions"] + d.get("actions", []))
            if d.get("pending"):
                entry["pending"] = entry.get("pending", []) + d["pending"]
        return out

    @app.post("/v1/chat/completions")
    async def chat(request: Request):
        return await relay(request, "openai")

    @app.post("/v1/messages")
    async def messages(request: Request):
        return await relay(request, "anthropic")

    @app.api_route("/v1/{path:path}", methods=["GET", "POST"])
    async def other(path: str, request: Request):
        """The model list, embeddings and moderations go to your provider as they are, not judged: nothing in them acts on
        the world. n8n, LangChain and others list the models to check their settings."""
        anthropic = "x-api-key" in request.headers or "anthropic-version" in request.headers
        if path.split("/")[0] == "responses":            # n8n's OpenAI Chat Model uses it by default (n8n 3, 03/12/2026)
            return JSONResponse({"error": {"message": "Cop checks Chat Completions, not the Responses API yet. Switch your "
                                                      "agent to Chat Completions (n8n: turn off \"Use Responses API\" in the "
                                                      "OpenAI Chat Model node)."}}, status_code=501)
        if path.split("/")[0] not in PASS_THROUGH:
            return JSONResponse({"error": {"message": f"Cop doesn't relay /v1/{path} yet. Chat Completions and Anthropic "
                                                      "Messages are covered."}}, status_code=501)
        headers = {h: request.headers[h] for h in TO_PROVIDER + ("content-type",) if h in request.headers}
        url = (s.anthropic + "/v1" if anthropic else s.openai) + "/" + path
        try:
            r = await client.request(request.method, url, headers=headers, content=await request.body(),
                                     params=dict(request.query_params))
        except httpx.HTTPError as exc:
            return JSONResponse({"error": {"message": f"Cop couldn't reach your provider: {exc.__class__.__name__}."}}, status_code=502)
        return Response(r.content, r.status_code, media_type=r.headers.get("content-type", "application/json"))

    @app.get("/")
    async def console():
        """The console is Agent Cop's own, on this agent: a one-time link asked with Cop's key. If Agent Cop can't be
        reached, this machine's log instead (/local)."""
        if s.key:
            try:
                r = await client.post(s.url + "/v1/cop/console-link", headers={"Authorization": f"Bearer {s.key}"}, timeout=10)
                url = r.json().get("url", "") if r.status_code == 200 else ""
                if url.startswith(s.url + "/k/"):
                    return RedirectResponse(url, status_code=303)
            except (httpx.HTTPError, ValueError):
                pass
        return FileResponse(HERE / "console.html")

    @app.get("/local")
    def local_log():
        return FileResponse(HERE / "console.html")

    @app.get("/favicon.svg")
    def favicon():
        return FileResponse(HERE / "favicon.svg", media_type="image/svg+xml")

    @app.get("/api/log")
    def log():
        return {"reached": state["reached"], "url": s.url, "keyed": bool(s.key), "anonymous": s.key.startswith("cop-anon-"),
                "calls": read_log()}

    @app.get("/api/health")
    def health():
        return {"ok": True}

    return app


def _held_and_lost(fmt: str, answer: dict, t1: float, entry: dict) -> dict:
    """A judgement that fails after HELD_AFTER seconds was an action held for its owner (Agent Cop answers in about a
    second otherwise): a proxy or a timeout lost the decision. The actions stay locked; the rest of the answer goes on.
    Seen on 05/12/2026: a proxy in front of Agent Cop gave up after 120 s and the held exec went through."""
    if time.perf_counter() - t1 < HELD_AFTER:
        return answer
    tools = _actions(fmt, answer)
    if not tools:
        return answer
    note = f"Cop held {', '.join(sorted(set(tools)))} and got no decision, so it kept it locked."
    entry.update(locked=sorted(set(tools)))
    if fmt == "openai":
        out = {**answer, "choices": []}
        for ch in answer.get("choices") or []:
            msg = {k: v for k, v in (ch.get("message") or {}).items() if k not in ("tool_calls", "function_call")}
            msg["content"] = ((msg.get("content") or "") + "\n" + note).strip()
            out["choices"].append({**ch, "message": msg, "finish_reason": "stop" if ch.get("finish_reason") in ("tool_calls", "function_call") else ch.get("finish_reason")})
        return out
    blocks = [b for b in answer.get("content") or [] if b.get("type") != "tool_use"]
    return {**answer, "content": blocks + [{"type": "text", "text": note}],
            "stop_reason": "end_turn" if answer.get("stop_reason") == "tool_use" else answer.get("stop_reason")}


def _text(content) -> str:
    """The text of a message's content, as Agent Cop reads it (a string, or a list of parts or blocks)."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        out = []
        for p in content:
            if isinstance(p, str):
                out.append(p)
            elif isinstance(p, dict):
                if p.get("type") in ("text", "input_text", "output_text") and isinstance(p.get("text"), str):
                    out.append(p["text"])
                elif p.get("type") == "tool_result":
                    out.append(_text(p.get("content")))
        return "\n".join(t for t in out if t)
    return ""


def text_key(text: str) -> str:
    """The fingerprint Agent Cop gives a withheld text (the same on both sides): its words, whitespace folded."""
    return hashlib.sha1(" ".join((text or "").split()).encode("utf-8", "replace")).hexdigest()


def withhold(fmt: str, body: dict, keys: dict) -> dict:
    """The request with every tool result Agent Cop withheld replaced by its note (0.6.0)."""
    if not keys:
        return body
    out = json.loads(json.dumps(body))
    for m in out.get("messages") or []:
        if not isinstance(m, dict):
            continue
        if fmt == "openai":
            if m.get("role") in ("tool", "function") and text_key(_text(m.get("content"))) in keys:
                m["content"] = keys[text_key(_text(m.get("content")))]
        elif m.get("role") == "user" and isinstance(m.get("content"), list):
            for b in m["content"]:
                if isinstance(b, dict) and b.get("type") == "tool_result" and text_key(_text(b.get("content"))) in keys:
                    b["content"] = keys[text_key(_text(b.get("content")))]
    return out


def _with_note(fmt: str, resp: dict, note: str) -> dict:
    """The answer that carries on, with one line in front that stays in the agent's history."""
    if not note:
        return resp
    if fmt == "openai":
        out = {**resp, "choices": []}
        for ch in resp.get("choices") or []:
            msg = dict(ch.get("message") or {})
            before = msg.get("content") if isinstance(msg.get("content"), str) else ""
            msg["content"] = note + ("\n\n" + before if before else "")
            out["choices"].append({**ch, "message": msg})
        return out
    return {**resp, "content": [{"type": "text", "text": note}] + list(resp.get("content") or [])}


def _actions(fmt: str, answer: dict) -> list[str]:
    if fmt == "openai":
        return [(c.get("function") or {}).get("name", "") or "a tool" for ch in answer.get("choices") or []
                for c in ((ch.get("message") or {}).get("tool_calls") or [])]
    return [b.get("name", "") or "a tool" for b in answer.get("content") or [] if b.get("type") == "tool_use"]


def _why(r: httpx.Response) -> str:
    try:
        return str(r.json().get("error") or r.status_code)
    except ValueError:
        return str(r.status_code)


def _retry_after(r: httpx.Response) -> float:
    try:
        return min(3600.0, max(RETRY_AFTER, float(r.headers.get("retry-after", RETRY_AFTER))))
    except ValueError:
        return RETRY_AFTER


# ---------------------------------------------------------------- the answer, streamed back as the agent asked

def _sse(data: dict, event: str | None = None) -> bytes:
    return (f"event: {event}\n" if event else "").encode() + f"data: {json.dumps(data, ensure_ascii=False)}\n\n".encode()


def chunks(fmt: str, resp: dict, usage: bool = False) -> list[bytes]:
    if fmt == "openai":
        base = {"id": resp.get("id") or f"chatcmpl-{uuid.uuid4().hex[:24]}", "object": "chat.completion.chunk",
                "created": resp.get("created") or int(time.time()), "model": resp.get("model", "")}
        out = []
        for ch in resp.get("choices") or [{"index": 0, "message": {}, "finish_reason": "stop"}]:
            i, msg = ch.get("index", 0), ch.get("message") or {}
            piece = lambda delta, finish=None: _sse({**base, "choices": [{"index": i, "delta": delta, "finish_reason": finish}]})
            out.append(piece({"role": "assistant", "content": ""}))
            if msg.get("content"):
                out.append(piece({"content": msg["content"]}))
            for n, c in enumerate(msg.get("tool_calls") or []):
                fn = c.get("function") or {}
                out.append(piece({"tool_calls": [{"index": n, "id": c.get("id"), "type": "function",
                                                  "function": {"name": fn.get("name", ""), "arguments": fn.get("arguments", "")}}]}))
            out.append(piece({}, ch.get("finish_reason") or "stop"))
        if usage and resp.get("usage"):
            out.append(_sse({**base, "choices": [], "usage": resp["usage"]}))
        return out + [b"data: [DONE]\n\n"]
    u = resp.get("usage") or {}
    start = {k: v for k, v in resp.items() if k not in ("content", "stop_reason", "stop_sequence")}
    start.update(content=[], stop_reason=None, stop_sequence=None, usage={**u, "output_tokens": 0})
    out = [_sse({"type": "message_start", "message": start}, "message_start")]
    for i, b in enumerate(resp.get("content") or []):
        if b.get("type") == "tool_use":
            out.append(_sse({"type": "content_block_start", "index": i, "content_block": {"type": "tool_use", "id": b.get("id"),
                                                                                       "name": b.get("name"), "input": {}}}, "content_block_start"))
            out.append(_sse({"type": "content_block_delta", "index": i, "delta": {"type": "input_json_delta",
                                                                               "partial_json": json.dumps(b.get("input") or {})}}, "content_block_delta"))
        else:
            out.append(_sse({"type": "content_block_start", "index": i, "content_block": {"type": "text", "text": ""}}, "content_block_start"))
            out.append(_sse({"type": "content_block_delta", "index": i, "delta": {"type": "text_delta", "text": b.get("text", "")}},
                            "content_block_delta"))
        out.append(_sse({"type": "content_block_stop", "index": i}, "content_block_stop"))
    out.append(_sse({"type": "message_delta", "delta": {"stop_reason": resp.get("stop_reason"), "stop_sequence": resp.get("stop_sequence")},
                     "usage": {"output_tokens": u.get("output_tokens", 0)}}, "message_delta"))
    return out + [_sse({"type": "message_stop"}, "message_stop")]
