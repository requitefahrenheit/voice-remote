#!/usr/bin/env python3
"""
Voice Command Poller - watches Cortex for voice-command entries,
executes them against OpenMind, writes results back to Cortex.
"""

import json
import time
import logging
import re
import httpx

CORTEX_URL = "https://cortex.fahrenheitrequited.dev"
OPENMIND_URL = "http://localhost:8250"
MCP_TOKEN = "emc2ymmv"
POLL_INTERVAL = 2

logging.basicConfig(level=logging.INFO, format="[%(asctime)s] %(message)s", datefmt="%H:%M:%S")
log = logging.getLogger("voice-poller")

processed_ids = set()

def cortex_mcp_call(tool_name, arguments):
    resp = httpx.post(
        f"{CORTEX_URL}/mcp?token={MCP_TOKEN}",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
              "params": {"name": tool_name, "arguments": {"params": arguments}}},
        headers={"Content-Type": "application/json"}, timeout=10
    )
    data = resp.json()
    if "result" in data and "content" in data["result"]:
        for block in data["result"]["content"]:
            if block.get("type") == "text":
                return json.loads(block["text"])
    return None

def search_commands():
    try:
        return cortex_mcp_call("cortex_search", {"query": "voice-command", "limit": 10}) or []
    except Exception as e:
        log.error(f"Search error: {e}")
        return []

def store_result(original, result_text):
    try:
        cortex_mcp_call("cortex_store", {
            "content": f"Voice result for: {original}\nResult: {result_text}",
            "tags": ["voice-result"], "source": "voice-poller"
        })
    except Exception as e:
        log.error(f"Store error: {e}")

def update_tags(entry_id, tags):
    try:
        cortex_mcp_call("cortex_update_tags", {"entry_id": entry_id, "tags": tags})
    except Exception as e:
        log.error(f"Tag update error: {e}")

def parse_command(content):
    text = content.lower().strip()
    for prefix in ["voice command:", "command:", "om:", "openmind:"]:
        if text.startswith(prefix):
            text = text[len(prefix):].strip()
    for pat in [r"^focus\s+on\s+(.+)", r"^show\s+(?:me\s+)?(.+)",
                r"^navigate\s+to\s+(.+)", r"^go\s+to\s+(.+)", r"^fly\s+to\s+(.+)"]:
        m = re.match(pat, text)
        if m: return {"action": "navigate", "query": m.group(1).strip()}
    for pat in [r"^search\s+(?:for\s+)?(.+)", r"^find\s+(.+)"]:
        m = re.match(pat, text)
        if m: return {"action": "search", "query": m.group(1).strip()}
    m = re.match(r"^switch\s+to\s+(stream|focus|triage|map)", text)
    if m: return {"action": "switch_view", "view": m.group(1)}
    return {"action": "navigate", "query": text}

def execute(cmd):
    try:
        if cmd["action"] == "navigate":
            resp = httpx.post(f"{OPENMIND_URL}/api/remote-command",
                             json={"action": "navigate", "query": cmd["query"]}, timeout=10)
            data = resp.json()
            if data.get("ok"):
                return f"Navigated to: {data.get('label', '?')[:60]}"
            return f"No match for: {cmd['query']}"
        elif cmd["action"] == "switch_view":
            httpx.post(f"{OPENMIND_URL}/api/remote-command",
                       json={"action": "switch_view", "view": cmd["view"]}, timeout=10)
            return f"Switched to {cmd['view']}"
        return "Unknown command"
    except Exception as e:
        return f"Error: {e}"

def poll_loop():
    log.info("Voice Poller started")
    while True:
        try:
            entries = search_commands()
            for entry in entries:
                eid = entry.get("id", "")
                tags = entry.get("tags", [])
                content = entry.get("content", "")
                if eid in processed_ids or "voice-processed" in tags or "voice-command" not in tags:
                    processed_ids.add(eid)
                    continue
                log.info(f"Command: {content[:80]}")
                cmd = parse_command(content)
                result = execute(cmd)
                log.info(f"Result: {result}")
                store_result(content, result)
                update_tags(eid, tags + ["voice-processed"])
                processed_ids.add(eid)
        except Exception as e:
            log.error(f"Poll error: {e}")
        time.sleep(POLL_INTERVAL)

if __name__ == "__main__":
    poll_loop()
