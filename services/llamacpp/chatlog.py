"""Record prompts and replies that pass through the llama.cpp relay and the PolyStrata gateway.

Recording is on only when LLM_CHAT_LOG_DIR is set. The web UI shows no notice, so the operator
has to tell users. Recorded API replies carry the X-Gnuvil-Chat-Logging header.
Request headers (API keys, identity tokens) are never written.
"""

import asyncio
from datetime import date, datetime, timedelta, timezone
import gzip
import json
import os
from pathlib import Path
import re
import sys
import threading
import time

KST = timezone(timedelta(hours=9))
PATHS = {"/completion", "/completions", "/infill", "/v1/completions", "/chat/completions",
         "/v1/chat/completions", "/responses", "/v1/responses", "/v1/messages"}
HEADER = "X-Gnuvil-Chat-Logging"
SENT_LIMIT = 8 * 1024 * 1024
REPLY_LIMIT = 32 * 1024 * 1024
FILE_NAME = re.compile(r"^(\d{4}-\d{2}-\d{2})\.jsonl$")
DATA_URL = re.compile(r"data:[\w/+.-]+;base64,[A-Za-z0-9+/=]{64,}")
BASE64 = re.compile(r"[A-Za-z0-9+/\r\n]+={0,2}")


def strip_blobs(value):
    """Keep the text of a request, not the bytes of attached images or audio."""
    if isinstance(value, str):
        value = DATA_URL.sub("<attached data removed>", value)
        if len(value) > 2048 and BASE64.fullmatch(value):
            return f"<base64 {len(value)} chars removed>"
        return value
    if isinstance(value, list):
        return [strip_blobs(item) for item in value]
    if isinstance(value, dict):
        return {key: strip_blobs(item) for key, item in value.items()}
    return value


def reply_items(raw, content_type):
    text = raw.decode("utf-8", "replace")
    if "text/event-stream" in content_type:
        for line in text.splitlines():
            if line.startswith("data:"):
                try:
                    yield json.loads(line[5:].strip())
                except ValueError:
                    continue
        return
    try:
        document = json.loads(text)
    except ValueError:
        return
    yield from document if isinstance(document, list) else [document]


def summarize_reply(raw, content_type):
    """Join streamed pieces back into the answer for every llama.cpp reply format."""
    text, reasoning, tools, extra = {}, {}, {}, {}

    def add(target, key, piece):
        if isinstance(piece, str) and piece:
            target[key] = target.get(key, "") + piece

    def add_tool(key, name=None, arguments=None):
        tool = tools.setdefault(key, {"name": "", "arguments": ""})
        if isinstance(name, str):
            tool["name"] += name
        if arguments is not None:
            tool["arguments"] += arguments if isinstance(arguments, str) else json.dumps(arguments, ensure_ascii=False)

    def add_blocks(blocks):
        for number, block in enumerate(blocks if isinstance(blocks, list) else []):
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use":
                add_tool(("block", number), block.get("name"), block.get("input"))
            add(reasoning, 0, block.get("thinking"))
            add(text, 0, block.get("text"))

    for item in reply_items(raw, content_type):
        if not isinstance(item, dict):
            continue
        for key in ("usage", "timings"):
            if isinstance(item.get(key), dict):
                extra[key] = item[key]
        kind = item.get("type")
        if isinstance(item.get("choices"), list):
            for choice in item["choices"]:
                index = choice.get("index", 0)
                part = choice.get("delta") or choice.get("message") or {}
                add(text, index, part.get("content"))
                add(text, index, choice.get("text"))
                add(reasoning, index, part.get("reasoning_content"))
                for number, call in enumerate(part.get("tool_calls") or []):
                    function = call.get("function") or {}
                    add_tool((index, call.get("index", number)), function.get("name"), function.get("arguments"))
        elif kind == "content_block_start":
            block = item.get("content_block") or {}
            if block.get("type") == "tool_use":
                add_tool(("block", item.get("index", 0)), block.get("name"))
        elif kind == "content_block_delta":
            delta = item.get("delta") or {}
            add(text, 0, delta.get("text"))
            add(reasoning, 0, delta.get("thinking"))
            if delta.get("partial_json"):
                add_tool(("block", item.get("index", 0)), arguments=delta["partial_json"])
        elif kind == "message":
            add_blocks(item.get("content"))
        elif kind == "response.output_text.delta":
            add(text, 0, item.get("delta"))
        elif kind == "response.reasoning_text.delta":
            add(reasoning, 0, item.get("delta"))
        elif kind == "response.completed":
            usage = (item.get("response") or {}).get("usage")
            if usage:
                extra["usage"] = usage
        elif item.get("object") == "response":
            for number, output in enumerate(item.get("output") or []):
                if output.get("type") == "function_call":
                    add_tool(("output", number), output.get("name"), output.get("arguments"))
                for part in output.get("content") or []:
                    add(reasoning if part.get("type") == "reasoning_text" else text, 0, part.get("text"))
        else:
            add(text, 0, item.get("content"))

    def collapse(values):
        ordered = [values[key] for key in sorted(values)]
        return ordered[0] if len(ordered) == 1 else ordered

    summary = dict(extra)
    if text:
        summary["reply"] = collapse(text)
    if reasoning:
        summary["reasoning"] = collapse(reasoning)
    if tools:
        summary["tool_calls"] = list(tools.values())
    if raw and not (text or reasoning or tools):
        summary["reply_raw"] = raw[:20000].decode("utf-8", "replace")
    return summary


class Exchange:
    def __init__(self, request, actor, *, ip=None, extra=None):
        self.started = time.time()
        self.path = request.path
        self.ip = ip or request.remote
        self.forwarded_for = request.headers.get("X-Forwarded-For")
        self.extra = dict(extra or {})
        self.encoding = request.headers.get("Content-Encoding", "").lower()
        self.user = {"uid": actor["uid"], "name": actor["name"]} if actor else None
        self.sent = bytearray()
        self.reply = bytearray()
        self.status = None
        self.content_type = ""
        self.complete = False
        self.client_left = False
        self.truncated = False

    def _keep(self, buffer, chunk, limit):
        room = limit - len(buffer)
        if len(chunk) > room:
            self.truncated = True
        buffer.extend(chunk[:max(room, 0)])

    def feed_request(self, chunk):
        self._keep(self.sent, chunk, SENT_LIMIT)

    async def copy_request(self, chunks):
        async for chunk in chunks:
            self.feed_request(chunk)
            yield chunk

    def feed_reply(self, chunk):
        self._keep(self.reply, chunk, REPLY_LIMIT)

    def record(self):
        sent = bytes(self.sent)
        try:
            if self.encoding == "gzip":
                sent = gzip.decompress(sent)
            body = strip_blobs(json.loads(sent))
        except (ValueError, OSError, EOFError, RecursionError):
            body = {"unparsed": sent[:20000].decode("utf-8", "replace")}
        return {
            "time": datetime.fromtimestamp(self.started, KST).isoformat(timespec="seconds"),
            "seconds": round(time.time() - self.started, 2),
            "user": self.user,
            "ip": self.ip,
            "forwarded_for": self.forwarded_for,
            "path": self.path,
            "status": self.status,
            "model": body.get("model") if isinstance(body, dict) else None,
            "complete": self.complete,
            "client_left": self.client_left,
            "truncated": self.truncated,
            "request": body,
            **self.extra,
            **summarize_reply(bytes(self.reply), self.content_type),
        }


class ChatLog:
    def __init__(self, directory, days=30):
        if days < 1:
            raise ValueError("LLM_CHAT_LOG_DAYS must be at least 1")
        self.directory = Path(directory)
        self.days = days
        self.lock = threading.Lock()

    @classmethod
    def from_env(cls):
        directory = os.environ.get("LLM_CHAT_LOG_DIR")
        if not directory:
            return None
        chat_log = cls(directory, int(os.environ.get("LLM_CHAT_LOG_DAYS") or 30))
        if not os.access(directory, os.W_OK | os.X_OK):
            print(f"chat log: {directory} is not writable; conversations will NOT be saved", file=sys.stderr, flush=True)
        return chat_log

    def write(self, record):
        data = (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8", "backslashreplace")
        path = self.directory / f"{record['time'][:10]}.jsonl"
        with self.lock:
            descriptor = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            with os.fdopen(descriptor, "ab") as file:
                file.write(data)

    async def finish(self, exchange):
        # Saving must never break the reply a user is receiving.
        try:
            await asyncio.to_thread(lambda: self.write(exchange.record()))
        except Exception as error:
            print(f"chat log: could not save a request ({type(error).__name__})", file=sys.stderr, flush=True)

    def purge(self, today=None):
        cutoff = (today or datetime.now(KST).date()) - timedelta(days=self.days)
        for path in self.directory.iterdir():
            match = FILE_NAME.match(path.name)
            if match and date.fromisoformat(match[1]) < cutoff:
                path.unlink(missing_ok=True)

    async def purge_forever(self):
        while True:
            try:
                self.purge()
            except (OSError, ValueError) as error:
                print(f"chat log: cleanup failed ({type(error).__name__})", file=sys.stderr, flush=True)
            await asyncio.sleep(6 * 3600)
