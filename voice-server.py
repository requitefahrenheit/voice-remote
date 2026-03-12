#!/usr/bin/env python3
"""
OpenMind Voice Remote v2

Full voice assistant: speech-in → Claude (or local) → ElevenLabs TTS → speech-out
With conversation history for multi-turn context.

Port: 8255
Tunnel: voice.fahrenheitrequited.dev
"""

import re
import json
import logging
import base64
from pathlib import Path
from collections import defaultdict

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse
import uvicorn

PORT = 8255
OPENMIND_URL = "http://localhost:8250"

# ---- ElevenLabs Config ----
ELEVENLABS_API_KEY = "sk_5fc69cce070b63246aa17c7ee982faacae832662dc2657a0"
ELEVENLABS_VOICE_ID = "CKfuQaJKfvUG2Wtrda3Y"  # French female
ELEVENLABS_MODEL = "eleven_flash_v2_5"  # Low latency
ELEVENLABS_URL = "https://api.elevenlabs.io/v1/text-to-speech"

# ---- Claude API Config ----
USE_CLAUDE = True  # Claude Sonnet with OpenMind MCP
ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "")
ANTHROPIC_API_URL = "https://api.anthropic.com/v1/messages"
MODEL = "claude-sonnet-4-5-20250929"
MCP_TOKEN = os.environ.get('VOICE_TOKEN', 'emc2ymmv')
OPENMIND_MCP = {"type": "url", "url": f"https://om.fahrenheitrequited.dev/mcp?token={MCP_TOKEN}", "name": "openmind"}

SYSTEM_PROMPT = """You are a voice assistant for OpenMind, a personal knowledge workspace.
When the user says something, determine their intent and use the appropriate OpenMind tool:
- "focus on X" / "show me X" / "go to X" → use focus_on tool with query
- "search for X" / "find X" → use search tool with query
- "add X" / "save X" / "remember X" → use add_node tool with content
- "switch to stream/focus/triage/map" → use switch_view tool
- "what's new" / "recent" → use recent_nodes tool
- "ask X" → use ask tool
Keep responses SHORT (1-2 sentences). Always use tools. You have conversation history for context."""

logging.basicConfig(level=logging.INFO, format="[%(asctime)s] %(message)s", datefmt="%H:%M:%S")
log = logging.getLogger("voice")
app = FastAPI(title="OpenMind Voice Remote")

# ---- Conversation History (per session, keyed by session_id) ----
sessions = defaultdict(list)  # session_id -> [{role, content}, ...]
MAX_HISTORY = 20

FRONTEND_PATH = Path(__file__).parent / "om-voice.html"

@app.get("/", response_class=HTMLResponse)
async def index():
    return FRONTEND_PATH.read_text()

@app.get("/health")
async def health():
    return {"ok": True, "port": PORT, "mode": "claude" if USE_CLAUDE else "local",
            "elevenlabs": bool(ELEVENLABS_API_KEY)}


# ---- Local command parsing ----
def parse_local(text):
    t = text.lower().strip()
    for prefix in ["please ", "can you ", "could you ", "hey ", "um ", "uh "]:
        if t.startswith(prefix): t = t[len(prefix):]
    m = re.match(r"(?:switch|go|change)\s+to\s+(stream|focus|triage|map)", t)
    if m: return {"action": "switch_view", "view": m.group(1)}
    for pat in [r"^search\s+(?:for\s+)?(.+)", r"^find\s+(.+)",
                r"^what\s+do\s+i\s+know\s+about\s+(.+)", r"^look\s+up\s+(.+)"]:
        m = re.match(pat, t)
        if m: return {"action": "search", "query": m.group(1).strip()}
    for pat in [r"^(?:add|save|remember|store|capture)\s+(.+)"]:
        m = re.match(pat, t)
        if m: return {"action": "add", "content": m.group(1).strip()}
    for pat in [r"^focus\s+(?:on\s+)?(.+)", r"^show\s+(?:me\s+)?(.+)",
                r"^navigate\s+to\s+(.+)", r"^go\s+to\s+(.+)",
                r"^fly\s+to\s+(.+)", r"^open\s+(.+)"]:
        m = re.match(pat, t)
        if m: return {"action": "navigate", "query": m.group(1).strip()}
    return {"action": "navigate", "query": t}


async def execute_local(cmd):
    async with httpx.AsyncClient(timeout=15.0) as client:
        if cmd["action"] == "navigate":
            resp = await client.post(f"{OPENMIND_URL}/api/remote-command",
                                     json={"action": "navigate", "query": cmd["query"]})
            data = resp.json()
            if data.get("ok"):
                label = data.get("label", cmd["query"])[:60]
                return f"Navigating to {label}"
            return f"No match found for {cmd['query']}"
        elif cmd["action"] == "search":
            resp = await client.get(f"{OPENMIND_URL}/api/search", params={"q": cmd["query"], "limit": 5})
            results = resp.json()
            if results:
                labels = [r.get("label", "?")[:40] for r in results[:3]]
                return f"Found {len(results)} results: {', '.join(labels)}"
            return f"Nothing found for {cmd['query']}"
        elif cmd["action"] == "switch_view":
            await client.post(f"{OPENMIND_URL}/api/remote-command",
                              json={"action": "switch_view", "view": cmd["view"]})
            return f"Switched to {cmd['view']} view"
        elif cmd["action"] == "add":
            resp = await client.post(f"{OPENMIND_URL}/api/add", json={"content": cmd["content"]})
            data = resp.json()
            return f"Added: {data.get('label', 'new node')[:40]}"
        return "Command not recognized"


async def execute_claude(text, history):
    messages = history + [{"role": "user", "content": text}]
    payload = {
        "model": MODEL, "max_tokens": 1024, "system": SYSTEM_PROMPT,
        "messages": messages, "mcp_servers": [OPENMIND_MCP],
    }
    headers = {
        "Content-Type": "application/json",
        "x-api-key": ANTHROPIC_API_KEY,
        "anthropic-version": "2023-06-01",
        "anthropic-beta": "mcp-client-2025-04-04",
    }
    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.post(ANTHROPIC_API_URL, json=payload, headers=headers)
        if resp.status_code != 200:
            raise Exception(f"API error {resp.status_code}: {resp.text[:200]}")
        data = resp.json()
    response_text = ""
    tools_used = []
    for block in data.get("content", []):
        if block.get("type") == "text":
            response_text += block.get("text", "")
        elif block.get("type") == "mcp_tool_use":
            tools_used.append(block.get("name", ""))
    return response_text, tools_used


# ---- ElevenLabs TTS ----
async def synthesize_speech(text):
    """Convert text to speech via ElevenLabs. Returns base64 audio or None."""
    if not ELEVENLABS_API_KEY or not ELEVENLABS_VOICE_ID:
        return None
    clean = re.sub(r'<[^>]*>', '', text).strip()
    if not clean:
        return None
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.post(
                f"{ELEVENLABS_URL}/{ELEVENLABS_VOICE_ID}",
                headers={
                    "xi-api-key": ELEVENLABS_API_KEY,
                    "Content-Type": "application/json",
                },
                json={
                    "text": clean,
                    "model_id": ELEVENLABS_MODEL,
                    "voice_settings": {
                        "stability": 0.4,
                        "similarity_boost": 0.8,
                        "style": 0.3,
                    }
                }
            )
            if resp.status_code == 200:
                audio_b64 = base64.b64encode(resp.content).decode()
                log.info(f"[TTS] Generated {len(resp.content)} bytes audio")
                return audio_b64
            else:
                log.error(f"[TTS] Error {resp.status_code}: {resp.text[:200]}")
                return None
    except Exception as e:
        log.error(f"[TTS] Exception: {e}")
        return None


# ---- Main voice endpoint ----
@app.post("/api/voice")
async def voice_command(request: Request):
    body = await request.json()
    text = body.get("text", "").strip()
    session_id = body.get("session_id", "default")
    if not text:
        return JSONResponse({"error": "No text provided"}, status_code=400)

    log.info(f"[VOICE] [{session_id}] Input: {text}")
    history = sessions[session_id]

    try:
        if USE_CLAUDE:
            response_text, tools_used = await execute_claude(text, history)
        else:
            cmd = parse_local(text)
            log.info(f"[VOICE] Parsed: {cmd}")
            response_text = await execute_local(cmd)
            tools_used = [cmd["action"]]
    except Exception as e:
        log.error(f"[VOICE] Error: {e}")
        # Fallback to local
        try:
            cmd = parse_local(text)
            response_text = await execute_local(cmd)
            tools_used = [cmd["action"]]
        except Exception as e2:
            return JSONResponse({"error": str(e2)}, status_code=500)

    # Update conversation history
    history.append({"role": "user", "content": text})
    history.append({"role": "assistant", "content": response_text})
    if len(history) > MAX_HISTORY * 2:
        sessions[session_id] = history[-MAX_HISTORY * 2:]

    log.info(f"[VOICE] Response: {response_text}")

    # Generate ElevenLabs audio
    audio_b64 = await synthesize_speech(response_text)

    return JSONResponse({
        "text": response_text,
        "tools_used": tools_used,
        "audio": audio_b64,  # base64 mp3 or null
        "input": text,
        "session_id": session_id,
    })


@app.post("/api/voice/reset")
async def reset_session(request: Request):
    body = await request.json()
    sid = body.get("session_id", "default")
    sessions.pop(sid, None)
    return {"ok": True, "session_id": sid}


if __name__ == "__main__":
    mode = "Claude + MCP" if USE_CLAUDE else "Local parsing"
    tts = "ElevenLabs" if ELEVENLABS_API_KEY else "Browser TTS"
    log.info(f"Starting OpenMind Voice Remote on port {PORT} [{mode}] [{tts}]")
    uvicorn.run(app, host="127.0.0.1", port=PORT)
