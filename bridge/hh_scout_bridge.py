"""HH-Scout Claude bridge.

A tiny FastAPI service (systemd `hh-scout-bridge`) that turns an HTTP request into a single
headless `claude -p` call under the owner's subscription. hh-scout calls it at http://127.0.0.1:<port>.

Endpoints:
    GET  /health    -> {"ok": true, "model": "<default model>"}
    GET  /login     -> {"login_expires_at": "<ISO 8601>" | null}  (when the CLI login ends; no model call)
    POST /complete  -> {"text": str, "usage": {...}, "cost_usd": float | null}

Auth: header `X-Bridge-Token` must equal HH_BRIDGE_TOKEN from the environment.

Environment (see .env.bridge.example):
    HH_BRIDGE_TOKEN   shared secret, required (an empty token rejects every request)
    BRIDGE_MODEL      default model alias/id passed to `claude --model` (default: opus)
    BRIDGE_TIMEOUT    seconds to wait for the CLI before answering 504 (default: 150)
    BRIDGE_WORKDIR    cwd for the CLI; must NOT contain a CLAUDE.md (default: system temp dir)
    CLAUDE_BIN        path to the claude executable (default: "claude" from PATH)
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import tempfile
from typing import Any

from cmdline import build_cmd, login_expiry
from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

log = logging.getLogger("hh_scout_bridge")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

BRIDGE_TOKEN = os.environ.get("HH_BRIDGE_TOKEN", "")
BRIDGE_MODEL = os.environ.get("BRIDGE_MODEL", "opus")
BRIDGE_TIMEOUT = float(os.environ.get("BRIDGE_TIMEOUT", "150"))
# Reading pages takes minutes, not seconds: a measured company research ran 5 turns in 300 s.
BRIDGE_WEB_TIMEOUT = float(os.environ.get("BRIDGE_WEB_TIMEOUT", "900"))
BRIDGE_WORKDIR = os.environ.get("BRIDGE_WORKDIR") or tempfile.gettempdir()
CLAUDE_BIN = os.environ.get("CLAUDE_BIN", "claude")

LOGIN_STATUS_TIMEOUT = 15.0  # `claude auth status` reads local files: 0.1 s measured

MAX_PROMPT_CHARS = 200_000
MAX_MESSAGES = 20

app = FastAPI(title="hh-scout bridge", docs_url=None, redoc_url=None)


class Message(BaseModel):
    role: str = Field(pattern="^(user|assistant)$")
    content: str = Field(max_length=MAX_PROMPT_CHARS)


class CompleteRequest(BaseModel):
    system_text: str = Field(default="", max_length=MAX_PROMPT_CHARS)
    messages: list[Message] = Field(min_length=1, max_length=MAX_MESSAGES)
    model: str = ""  # empty -> BRIDGE_MODEL
    max_tokens: int = 8000  # accepted for API compatibility; the CLI decides
    allow_web: bool = False  # let the CLI read the open web (company research); everything else stays tool-less
    max_turns: int = Field(default=1, ge=1, le=12)


class CompleteResponse(BaseModel):
    text: str
    usage: dict[str, Any]
    cost_usd: float | None = None


def _check_token(token: str | None) -> None:
    if not BRIDGE_TOKEN or token != BRIDGE_TOKEN:
        raise HTTPException(status_code=401, detail="bad bridge token")


def _flatten(messages: list[Message]) -> str:
    """Collapse a chat history into one prompt for the single-turn CLI call."""
    if len(messages) == 1:
        return messages[0].content
    labels = {"user": "Пользователь", "assistant": "Ассистент (твой прошлый ответ)"}
    return "\n\n".join(f"{labels[m.role]}:\n{m.content}" for m in messages)


def _cli_env() -> dict[str, str]:
    env = dict(os.environ)
    # Never let the CLI believe it is nested inside an interactive Claude Code session.
    env.pop("CLAUDECODE", None)
    env.pop("CLAUDE_CODE_ENTRYPOINT", None)
    return env


def failure_reason(out: bytes, err: bytes, limit: int = 800) -> str:
    """Why did the CLI exit non-zero? stderr first; a usage-limit or auth failure arrives as a JSON envelope with
    `is_error` on stdout and an empty stderr (three night sittings on 28–29.09 failed with a blank reason), so
    stdout is read next; an empty pair is said out loud rather than shown as a blank."""
    tail = err.decode("utf-8", "replace").strip()
    if tail:
        return tail[-limit:]
    text = out.decode("utf-8", "replace").strip()
    if not text:
        return "(stdout и stderr пусты)"
    try:
        envelope = json.loads(text)
    except json.JSONDecodeError:
        return "stdout: " + text[-limit:]
    if isinstance(envelope, dict):
        result = envelope.get("result") or envelope.get("error") or envelope.get("message")
        if result:
            return str(result)[:limit]
    return "stdout: " + text[-limit:]


async def run_claude(system_text: str, prompt: str, model: str, *, allow_web: bool = False,
                     max_turns: int = 1) -> dict[str, Any]:
    cmd = build_cmd(CLAUDE_BIN, system_text, model, allow_web=allow_web, max_turns=max_turns)
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=BRIDGE_WORKDIR,
        env=_cli_env(),
    )
    timeout = BRIDGE_WEB_TIMEOUT if allow_web else BRIDGE_TIMEOUT
    try:
        out, err = await asyncio.wait_for(proc.communicate(prompt.encode("utf-8")), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        log.warning("claude CLI timed out after %.0fs (model=%s)", timeout, model)
        raise HTTPException(status_code=504, detail="claude CLI timeout")

    if proc.returncode != 0:
        reason = failure_reason(out, err)
        log.error("claude CLI exit %s: %s", proc.returncode, reason)
        raise HTTPException(status_code=502, detail=f"claude CLI exit {proc.returncode}: {reason}")
    try:
        envelope = json.loads(out.decode("utf-8"))
    except json.JSONDecodeError:
        log.error("claude CLI returned non-JSON: %r", out[:300])
        raise HTTPException(status_code=502, detail="claude CLI returned non-JSON envelope")
    if envelope.get("is_error"):
        log.error("claude CLI reported error: %s", str(envelope.get("result"))[:500])
        raise HTTPException(status_code=502, detail=f"claude error: {str(envelope.get('result'))[:500]}")
    return envelope


def _envelope_to_response(envelope: dict[str, Any]) -> CompleteResponse:
    usage = envelope.get("usage") or {}
    return CompleteResponse(
        text=str(envelope.get("result", "")),
        usage={
            "input_tokens": usage.get("input_tokens", 0),
            "output_tokens": usage.get("output_tokens", 0),
            "cache_read_input_tokens": usage.get("cache_read_input_tokens", 0),
            "cache_creation_input_tokens": usage.get("cache_creation_input_tokens", 0),
        },
        cost_usd=envelope.get("total_cost_usd"),
    )


@app.get("/health")
async def health() -> dict[str, Any]:
    return {"ok": True, "model": BRIDGE_MODEL}


@app.get("/login")
async def login(x_bridge_token: str | None = Header(default=None)) -> dict[str, str | None]:
    """When the CLI login ends (v9.66, decision #96). The date alone: the account's e-mail and organisation that
    `claude auth status` also prints stay here."""
    _check_token(x_bridge_token)
    proc = await asyncio.create_subprocess_exec(
        CLAUDE_BIN, "auth", "status",
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        cwd=BRIDGE_WORKDIR,
        env=_cli_env(),
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=LOGIN_STATUS_TIMEOUT)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        raise HTTPException(status_code=504, detail="claude auth status timeout")
    try:
        return {"login_expires_at": login_expiry(out.decode("utf-8", "replace"))}
    except ValueError:
        log.error("claude auth status: exit %s, unreadable output", proc.returncode)
        raise HTTPException(status_code=502, detail="claude auth status returned unexpected output")


@app.post("/complete", response_model=CompleteResponse)
async def complete(req: CompleteRequest, x_bridge_token: str | None = Header(default=None)) -> CompleteResponse:
    _check_token(x_bridge_token)
    model = req.model or BRIDGE_MODEL
    prompt = _flatten(req.messages)
    log.info("complete: model=%s system=%d chars prompt=%d chars%s", model, len(req.system_text), len(prompt),
             f" web={req.max_turns} turns" if req.allow_web else "")
    envelope = await run_claude(req.system_text, prompt, model, allow_web=req.allow_web, max_turns=req.max_turns)
    resp = _envelope_to_response(envelope)
    log.info("complete: done, %d chars out, cost=%s", len(resp.text), resp.cost_usd)
    return resp
