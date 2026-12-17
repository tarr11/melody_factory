"""Per-invocation token & API-equivalent USD cost extraction across Codex, Claude, and AGY CLIs."""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import re
from typing import Any

from .bandit import DEFAULT_MODEL_CARDS, ModelCardSpec

_CODEX_TOKENS_RE = re.compile(r"tokens\s+used\s*\n\s*([0-9][0-9,]*)", re.IGNORECASE)
_CODEX_SESSION_ID_RE = re.compile(r"^[ \t]*session id:[ \t]*([a-z0-9_-]+)[ \t]*\r?$", re.IGNORECASE | re.MULTILINE)
CODEX_LOG_HEADER_CHARS = 4_096


@dataclass(frozen=True)
class UsageMetrics:
    uncached_input_tokens: int = 0
    cached_tokens: int = 0
    cache_write_tokens: int = 0
    output_tokens: int = 0
    est_cost_usd: float = 0.0
    cost_reliable: bool = False

    @property
    def total_tokens(self) -> int:
        return self.uncached_input_tokens + self.cached_tokens + self.cache_write_tokens + self.output_tokens

    def learning_cost_usd(self, pool: str) -> float | None:
        if self.est_cost_usd > 0.0 and (pool != "codex" or self.cost_reliable):
            return self.est_cost_usd
        return None


def find_model_card(
    pool: str,
    model: str,
    cards: tuple[ModelCardSpec, ...] | list[ModelCardSpec] = DEFAULT_MODEL_CARDS,
) -> ModelCardSpec | None:
    key = f"{pool}:{model}"
    for c in cards:
        if c.card_key == key:
            return c
    # Match canonical suffix if CLI model id passed (e.g. gpt-6.2-astra -> astra)
    low = model.lower()
    for c in cards:
        if c.pool == pool and c.model.lower() in low:
            return c
    return None


def price_tokens_usd(
    *,
    pool: str,
    model: str,
    uncached_input_tokens: int,
    cached_tokens: int,
    cache_write_tokens: int = 0,
    output_tokens: int,
    reported_cost_usd: float | None = None,
    cards: tuple[ModelCardSpec, ...] | list[ModelCardSpec] = DEFAULT_MODEL_CARDS,
) -> float:
    if reported_cost_usd is not None and reported_cost_usd > 0.0:
        return round(float(reported_cost_usd), 6)
    eff_in = max(0, uncached_input_tokens) + int(round(max(0, cache_write_tokens) * 1.25))
    card = find_model_card(pool, model, cards)
    if card is not None:
        return card.compute_cost_usd(
            uncached_input_tokens=eff_in,
            cached_tokens=cached_tokens,
            output_tokens=output_tokens,
        )
    # Conservative default ($2.50 / $0.25 / $12.00 per MTok)
    cost = (
        eff_in * 2.50
        + max(0, cached_tokens) * 0.25
        + max(0, output_tokens) * 12.00
    ) / 1_000_000.0
    return round(cost, 6)


def parse_codex_session_tokens_since(
    session_dir: Path | None,
    *,
    started_at: float | None = None,
    session_id: str | None = None,
) -> tuple[int, int, int] | None:
    """Read the exact rollout's latest token totals. Keep started_at for existing callers."""
    if session_dir is None or not session_id or not re.fullmatch(r"[a-zA-Z0-9_-]+", session_id):
        return None
    for path in (session_dir / "sessions").rglob(f"*{session_id}*.jsonl"):
        try:
            with path.open(encoding="utf-8", errors="replace") as rollout:
                meta = json.loads(rollout.readline())
                payload = meta.get("payload") if isinstance(meta, dict) else None
                if not (isinstance(payload, dict) and meta.get("type") == "session_meta"
                        and payload.get("id") == session_id):
                    continue
                latest = None
                for line in rollout:
                    if '"total_token_usage"' not in line:
                        continue
                    try:
                        event = json.loads(line)
                        payload = event.get("payload") if isinstance(event, dict) else None
                        info = (payload.get("info") or payload) if isinstance(payload, dict) else None
                        total = info.get("total_token_usage") if isinstance(info, dict) else None
                        if not isinstance(total, dict):
                            continue
                        raw_in = int(total.get("input_tokens") or 0)
                        cached = int(total.get("cached_input_tokens") or 0)
                        out_tok = int(total.get("output_tokens") or 0)
                    except (TypeError, ValueError, OverflowError):
                        continue
                    uncached = max(0, raw_in - cached)
                    if min(raw_in, cached, out_tok) >= 0 and uncached + cached + out_tok > 0:
                        latest = (uncached, cached, out_tok)
                if latest is not None:
                    return latest
        except (OSError, json.JSONDecodeError):
            continue
    return None


def unwrap_cli_output_and_usage(
    raw_text: str,
    *,
    log_text: str = "",
    pool: str,
    model: str,
    cards: tuple[ModelCardSpec, ...] | list[ModelCardSpec] = DEFAULT_MODEL_CARDS,
    codex_session_dir: Path | None = None,
    started_at: float | None = None,
    codex_session_id: str | None = None,
) -> tuple[str, UsageMetrics]:
    """Unwrap `--output-format json` envelopes (if present) and extract exact token/cost metrics."""
    stripped = raw_text.strip()
    unwrapped = raw_text
    uncached_in = 0
    cached_in = 0
    cache_write = 0
    out_tok = 0
    reported_usd: float | None = None

    # 1. Single JSON object envelope (`claude -p --output-format json` or `agy -p --output-format json`),
    #    allowing leading status lines such as `root agent idle; waiting for 1 background task(s) to finish`.
    obj: dict[str, Any] | None = None
    if stripped.endswith("}"):
        if stripped.startswith("{"):
            try:
                parsed = json.loads(stripped)
                if isinstance(parsed, dict):
                    obj = parsed
            except json.JSONDecodeError:
                obj = None
        if obj is None:
            idx = stripped.rfind("\n{")
            while idx != -1:
                try:
                    parsed = json.loads(stripped[idx + 1 :])
                    if isinstance(parsed, dict):
                        obj = parsed
                        break
                except json.JSONDecodeError:
                    idx = stripped.rfind("\n{", 0, idx)
        if isinstance(obj, dict) and (
            "modelUsage" in obj or "usage" in obj or "total_cost_usd" in obj or "stats" in obj
        ):
            if isinstance(obj.get("result"), str):
                unwrapped = obj["result"]
            elif isinstance(obj.get("response"), str):
                unwrapped = obj["response"]
            if obj.get("total_cost_usd") is not None:
                try:
                    reported_usd = float(obj["total_cost_usd"])
                except (TypeError, ValueError):
                    reported_usd = None
            mu = obj.get("modelUsage")
            if isinstance(mu, dict) and mu:
                # Claude Code `modelUsage` accumulates across the entire session (including compactions),
                # whereas top-level `usage` resets on compaction and only reflects the final segment.
                mu_in = mu_cw = mu_cr = mu_out = 0
                mu_cost = 0.0
                for entry in mu.values():
                    if not isinstance(entry, dict):
                        continue
                    mu_in += int(entry.get("inputTokens") or 0)
                    mu_cw += int(entry.get("cacheCreationInputTokens") or 0)
                    mu_cr += int(entry.get("cacheReadInputTokens") or 0)
                    mu_out += int(entry.get("outputTokens") or 0)
                    if entry.get("costUSD") is not None:
                        try:
                            mu_cost += float(entry["costUSD"])
                        except (TypeError, ValueError):
                            pass
                if mu_in + mu_cw + mu_cr + mu_out > 0:
                    uncached_in = mu_in
                    cache_write = mu_cw
                    cached_in = mu_cr
                    out_tok = mu_out
                    if reported_usd is None and mu_cost > 0.0:
                        reported_usd = mu_cost
            if uncached_in + cache_write + cached_in + out_tok == 0:
                u = obj.get("usage") or obj.get("stats") or {}
                if isinstance(u, dict):
                    # Claude and AGY separate uncached input_tokens from cache_read[_input]_tokens & cache_creation
                    in_base = int(u.get("input_tokens") or u.get("prompt_tokens") or 0)
                    cache_create = int(u.get("cache_creation_input_tokens") or 0)
                    cache_read = int(
                        u.get("cache_read_input_tokens")
                        or u.get("cache_read_tokens")
                        or u.get("cached_tokens")
                        or u.get("cached_input_tokens")
                        or 0
                    )
                    if (
                        "cache_read_input_tokens" in u
                        or "cache_creation_input_tokens" in u
                        or "cache_read_tokens" in u
                    ):
                        uncached_in = in_base
                        cache_write = cache_create
                        cached_in = cache_read
                    else:
                        cached_in = cache_read
                        uncached_in = max(0, in_base - cached_in)
                    thinking_tok = int(u.get("thinking_tokens") or 0)
                    out_tok = int(u.get("output_tokens") or u.get("candidates_token_count") or u.get("completion_tokens") or 0) + thinking_tok

    # 2. Codex `--json` NDJSON stream (`turn.completed` + `item.completed`)
    if uncached_in + cached_in + out_tok == 0 and "\n" in stripped and '"turn.completed"' in stripped:
        msgs: list[str] = []
        for ln in stripped.splitlines():
            ln_s = ln.strip()
            if not ln_s.startswith("{"):
                continue
            try:
                ev = json.loads(ln_s)
            except json.JSONDecodeError:
                continue
            if not isinstance(ev, dict):
                continue
            if ev.get("type") == "turn.completed" and isinstance(ev.get("usage"), dict):
                u = ev["usage"]
                raw_in = int(u.get("input_tokens") or 0)
                c_in = int(u.get("cached_input_tokens") or 0)
                uncached_in += max(0, raw_in - c_in)
                cached_in += c_in
                out_tok += int(u.get("output_tokens") or 0)
            elif ev.get("type") == "item.completed" and isinstance(ev.get("item"), dict):
                it = ev["item"]
                if isinstance(it.get("text"), str):
                    msgs.append(it["text"])
        if msgs and unwrapped == raw_text:
            unwrapped = msgs[-1]

    # 2b. Pi `--mode json` NDJSON stream (`turn_end` / `agent_end`)
    if (
        uncached_in + cached_in + out_tok == 0
        and "\n" in stripped
        and ('"turn_end"' in stripped or '"agent_end"' in stripped)
    ):
        pi_msgs: list[str] = []
        pi_cost_usd = 0.0
        saw_provider_cost = False
        for ln in stripped.splitlines():
            ln_s = ln.strip()
            if not ln_s.startswith("{"):
                continue
            try:
                ev = json.loads(ln_s)
            except json.JSONDecodeError:
                continue
            if not isinstance(ev, dict):
                continue
            if ev.get("type") == "turn_end" and isinstance(ev.get("message"), dict):
                msg = ev["message"]
                if msg.get("role") != "assistant":
                    continue
                u = msg.get("usage")
                if isinstance(u, dict):
                    uncached_in += int(u.get("input") or 0)
                    cache_write += int(u.get("cacheWrite") or 0)
                    cached_in += int(u.get("cacheRead") or 0)
                    out_tok += int(u.get("output") or 0) + int(u.get("reasoning") or 0)
                    c = u.get("cost")
                    if isinstance(c, dict) and c.get("totalFromProvider") and float(c.get("total") or 0.0) > 0.0:
                        pi_cost_usd += float(c["total"])
                        saw_provider_cost = True
                content = msg.get("content")
                if isinstance(content, list):
                    txt_parts = [
                        str(block.get("text") or "")
                        for block in content
                        if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str)
                    ]
                    joined = "\n".join(p for p in txt_parts if p).strip()
                    if joined:
                        pi_msgs.append(joined)
        if saw_provider_cost and pi_cost_usd > 0.0:
            reported_usd = pi_cost_usd
        if pi_msgs and unwrapped == raw_text:
            unwrapped = pi_msgs[-1]

    # 3. Codex rollout session `.jsonl` (exact input/cached/output breakdown)
    if uncached_in + cached_in + cache_write + out_tok == 0 and pool == "codex":
        if codex_session_id is None:
            header = log_text[:CODEX_LOG_HEADER_CHARS]
            if len(log_text) > CODEX_LOG_HEADER_CHARS:
                header = header.rpartition("\n")[0]
            banner = _CODEX_SESSION_ID_RE.search(header)
            if banner:
                codex_session_id = banner[1]
        sess_toks = parse_codex_session_tokens_since(
            codex_session_dir, started_at=started_at, session_id=codex_session_id,
        )
        if sess_toks is not None:
            uncached_in, cached_in, out_tok = sess_toks

    # 4. Fallback: `tokens used\n43,986` printed by `codex exec` in worker.log / stderr
    if uncached_in + cached_in + out_tok == 0:
        matches = _CODEX_TOKENS_RE.findall(f"{log_text}\n{raw_text}")
        if matches:
            total_tok = int(matches[-1].replace(",", ""))
            # Typical agentic mix when only aggregate total is printed: 20% uncached in, 65% cached in, 15% out
            uncached_in = int(total_tok * 0.20)
            cached_in = int(total_tok * 0.65)
            out_tok = max(0, total_tok - uncached_in - cached_in)

    cost_usd = price_tokens_usd(
        pool=pool,
        model=model,
        uncached_input_tokens=uncached_in,
        cached_tokens=cached_in,
        cache_write_tokens=cache_write,
        output_tokens=out_tok,
        reported_cost_usd=reported_usd,
        cards=cards,
    )
    return unwrapped, UsageMetrics(
        uncached_input_tokens=uncached_in,
        cached_tokens=cached_in,
        cache_write_tokens=cache_write,
        output_tokens=out_tok,
        est_cost_usd=cost_usd,
        cost_reliable=cost_usd > 0.0,
    )
