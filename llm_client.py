import json
import os
import re
import time
import urllib.error
import urllib.request
from pathlib import Path

_ROOT = Path(__file__).resolve().parent


def _dotenv(name: str) -> str:
    """Read a setting from the gitignored `.env` next to this file.

    Keys must never live in tracked source, but requiring `export` on every shell
    is a poor default for a loop that runs unattended for hours.
    """
    env = _ROOT / ".env"
    if not env.is_file():
        return ""
    for line in env.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        if key.strip() == name:
            return value.strip().strip("\'\"")
    return ""


def call_llm(
    system_prompt: str,
    user_prompt: str,
    max_tokens: int = 2048,
    temperature: float = 0.2,
    retries: int = 3,
) -> str:
    turn = chat(
        [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        max_tokens=max_tokens,
        temperature=temperature,
        retries=retries,
    )
    return str(turn[0])


def chat(
    messages: list[dict],
    tools: list[dict] | None = None,
    max_tokens: int = 2048,
    temperature: float = 0.2,
    retries: int = 3,
    model: str | None = None,
) -> tuple[str, list[dict], str]:
    """One chat turn.

    Returns (text, tool_calls, reasoning). `tool_calls` is a list of
    {"id": str, "name": str, "arguments": dict}. If the endpoint does not support
    the `tools` field, or the model emits a ```tool block instead, the block protocol
    is parsed out of the text so agents work against plain completion servers too.
    `reasoning` is the model's own thinking: taken from the reasoning fields a
    reasoning server returns, or from inline <think> blocks, and never sent back as
    part of the answer.
    """
    api_url = os.environ.get("LLM_API_URL", "http://localhost:3001/v1/chat/completions")
    # No key in source: set LLM_API_KEY, or put it in the project's `.env` (gitignored).
    # An endpoint that needs no key still works (no Authorization header is sent).
    api_key = os.environ.get("LLM_API_KEY") or _dotenv("LLM_API_KEY")
    # `model` overrides LLM_MODEL: the compactor can use a cheaper model than the agents.
    model = model or os.environ.get("LLM_MODEL", "auto")
    timeout = int(os.environ.get("LLM_TIMEOUT", "120"))

    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    last_err: str = "no attempt made"
    for attempt in range(1, retries + 1):
        payload = {
            "model": model,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "messages": messages,
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = os.environ.get("LLM_TOOL_CHOICE", "auto")
        try:
            req = urllib.request.Request(
                api_url,
                data=json.dumps(payload).encode("utf-8"),
                headers=headers,
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw_body = resp.read().decode("utf-8")
            parsed = json.loads(raw_body)
            msg = parsed["choices"][0]["message"]
            text = msg.get("content") or ""
            reasoning = _reasoning_of(msg)
            text, inline_reasoning = _split_thinking(text)
            reasoning = (reasoning + "\n" + inline_reasoning).strip() if inline_reasoning else reasoning
            calls = _normalise_tool_calls(msg.get("tool_calls")) or _parse_tool_blocks(text)
            return text, calls, reasoning
        except urllib.error.HTTPError as exc:
            # The server's own error body is the useful part: a wrong model name or a
            # wrong path must be visible, not a bare "request failed".
            try:
                detail = exc.read().decode("utf-8", errors="replace")[:400]
            except OSError:
                detail = ""
            last_err = f"HTTP {exc.code} {detail or exc.reason}"
            if exc.code in (401, 404) and attempt < retries:
                break  # a bad path/model will not fix itself by retrying
            if attempt < retries:
                time.sleep(2 * attempt)
        except (urllib.error.URLError, TimeoutError, KeyError, json.JSONDecodeError) as exc:
            last_err = str(exc)
            # Retry without the tools field: some OpenAI-compatible servers reject it.
            tools = None if tools else tools
            if attempt < retries:
                time.sleep(2 * attempt)

    raise RuntimeError(f"LLM request failed after {retries} retries: {last_err}")


def compact_context(
    messages: list[dict],
    instructions: str,
    max_tokens: int = 800,
    model: str | None = None,
) -> str:
    """Ask the API to compact a transcript (what Zed's /compact does to the context).

    Sends no tools, uses a low temperature and can use a cheaper model via
    `COMPACT_MODEL` / `LLM_COMPACT_MODEL`. Raises RuntimeError if the API cannot do it,
    so callers can fall back to a deterministic offline digest.
    """
    model = model or os.environ.get("COMPACT_MODEL") or os.environ.get("LLM_COMPACT_MODEL")
    transcript = [
        {"role": m.get("role", "user"), "content": str(m.get("content") or "")[:1500]}
        for m in messages
        if str(m.get("content") or "").strip()
    ]
    request = (
        [{"role": "system", "content": instructions}]
        + transcript
        + [{"role": "user", "content": "Write the compacted brief now. Nothing else."}]
    )
    turn = chat(request, tools=None, max_tokens=max_tokens, temperature=0.1, model=model)
    # A stubbed client may return only (text, calls).
    return str(turn[0]).strip()


def _reasoning_of(msg: dict) -> str:
    """Reasoning a server may return outside the answer field."""
    for key in ("reasoning_content", "reasoning", "thinking", "reasoning_text"):
        value = msg.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
        if isinstance(value, list):
            parts = [str(item.get("text", "")) for item in value if isinstance(item, dict)]
            joined = "\n".join(part for part in parts if part.strip())
            if joined:
                return joined.strip()
    return ""


_THINKING = re.compile(
    r"<(?:think|thinking|thought|analysis)>(.*?)</(?:think|thinking|thought|analysis)>",
    re.DOTALL,
)


def _split_thinking(text: str) -> tuple[str, str]:
    """Pull inline thinking out of the answer so the board can show it separately."""
    blocks = [block.strip() for block in _THINKING.findall(text)]
    if not blocks:
        return text, ""
    cleaned = _THINKING.sub("", text).strip()
    return cleaned, "\n\n".join(block for block in blocks if block)


def _normalise_tool_calls(raw: list | None) -> list[dict]:
    out: list[dict] = []
    for call in raw or []:
        fn = call.get("function", call)
        args = fn.get("arguments")
        if isinstance(args, str):
            try:
                args = json.loads(args) if args.strip() else {}
            except json.JSONDecodeError:
                args = {"_raw": args}
        out.append(
            {
                "id": call.get("id", ""),
                "name": fn.get("name", ""),
                "arguments": args if isinstance(args, dict) else {"_raw": str(args)},
            }
        )
    return out


_TOOL_BLOCK = re.compile(r"```(?:json|tool|tool_call)\s*(\{.*?\})\s*```", re.DOTALL)


def _parse_tool_blocks(text: str) -> list[dict]:
    """Fallback protocol for models that cannot emit native tool_calls."""
    out: list[dict] = []
    for blob in _TOOL_BLOCK.findall(text):
        try:
            data = json.loads(blob)
        except json.JSONDecodeError:
            continue
        if not isinstance(data, dict):
            continue
        inner = data.get("function") if isinstance(data.get("function"), dict) else None
        name = data.get("name") or (inner or {}).get("name")
        args = data.get("arguments") or (inner or {}).get("arguments") or {}
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except json.JSONDecodeError:
                args = {"_raw": args}
        if name:
            out.append({"id": data.get("id", ""), "name": name, "arguments": args})
    return out
