"""The only module that talks to model APIs. Gemini Flash primary, Groq
automatic fallback, one provider interface, token accounting on every call.

Interface consumed by selector/narrator/pipeline:
* ``complete_json(prompt) -> JsonResult`` — structured output, payload parsed
* ``stream_text(prompt) -> Iterator[str]`` — prose deltas
* ``last_usage`` — Usage of the most recent call (streaming included)
* ``fallback_engaged`` — True once Groq had to take over, for telemetry

Both providers are called over plain REST with httpx: no vendor SDKs, so the
container stays slim and the cold start short. Failures raise; callers
(selector/narrator) degrade to the deterministic paths.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from typing import Any, Iterator, Optional

import httpx

GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models"
GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"

DEFAULT_GEMINI_MODEL = "gemini-2.5-flash"
# llama-3.3-70b-versatile was retired by Groq (shutdown 2026-08-16; API
# returns 404 model_not_found). gpt-oss-120b is Groq's listed replacement.
DEFAULT_GROQ_MODEL = "openai/gpt-oss-120b"

TIMEOUT_S = 20.0


def _env(name: str) -> str:
    """Env values sometimes arrive with pasted wrapping quotes; strip them.
    Never log or echo the value."""
    return os.environ.get(name, "").strip().strip("'\"")


@dataclass(frozen=True)
class Usage:
    tokens_in: int
    tokens_out: int


@dataclass(frozen=True)
class JsonResult:
    payload: Any
    model: str
    provider: str
    tokens_in: int
    tokens_out: int


class ModelProvider:
    def __init__(
        self,
        gemini_key: str = "",
        groq_key: str = "",
        gemini_model: str = DEFAULT_GEMINI_MODEL,
        groq_model: str = DEFAULT_GROQ_MODEL,
        timeout_s: float = TIMEOUT_S,
    ):
        self._gemini_key = gemini_key
        self._groq_key = groq_key
        self._gemini_model = gemini_model
        self._groq_model = groq_model
        self._timeout = timeout_s
        self.last_usage: Optional[Usage] = None
        # Model that actually served the last call. Gemini reroutes retired
        # names (gemini-2.5-flash is served by gemini-3.5-flash-lite), so the
        # configured name is not evidence of what ran.
        self.last_model: Optional[str] = None
        self.fallback_engaged = False
        # One entry per HTTP attempt: provider, op, status ("ok", an HTTP
        # code, or an exception name) and wall ms. Lets the benchmark split
        # latency into model time vs time lost to 429s and failed attempts.
        self.call_log: list[dict] = []

    # -- public interface ---------------------------------------------------

    def complete_json(self, prompt: str) -> JsonResult:
        """Structured output. Gemini first, Groq on any failure. Raises only
        when every configured provider failed."""
        self._reset_usage()
        errors: list[str] = []
        if self._gemini_key:
            try:
                return self._attempt("gemini", "json", lambda: self._gemini_json(prompt))
            except Exception as exc:
                errors.append(f"gemini: {type(exc).__name__}")
        if self._groq_key:
            try:
                if self._gemini_key:
                    self.fallback_engaged = True
                return self._attempt("groq", "json", lambda: self._groq_json(prompt))
            except Exception as exc:
                errors.append(f"groq: {type(exc).__name__}")
        raise RuntimeError("no model provider succeeded: " + "; ".join(errors))

    def stream_text(self, prompt: str) -> Iterator[str]:
        """Prose deltas. Gemini streaming first, Groq streaming on failure.
        ``last_usage`` is set once the stream finishes."""
        self._reset_usage()
        if self._gemini_key:
            t0 = time.perf_counter()
            try:
                yield from self._gemini_stream(prompt)
                self._record("gemini", "stream", t0, None)
                return
            except Exception as exc:
                self._record("gemini", "stream", t0, exc)
        if self._groq_key:
            if self._gemini_key:
                self.fallback_engaged = True
            t0 = time.perf_counter()
            try:
                yield from self._groq_stream(prompt)
            except Exception as exc:
                self._record("groq", "stream", t0, exc)
                raise
            self._record("groq", "stream", t0, None)
            return
        raise RuntimeError("no model provider configured")

    def _reset_usage(self) -> None:
        """A failed call must not inherit the previous call's tokens/model."""
        self.last_usage = None
        self.last_model = None

    def _attempt(self, provider: str, op: str, fn):
        t0 = time.perf_counter()
        try:
            out = fn()
        except Exception as exc:
            self._record(provider, op, t0, exc)
            raise
        self._record(provider, op, t0, None)
        return out

    def _record(self, provider: str, op: str, t0: float, exc) -> None:
        if exc is None:
            status = "ok"
        elif isinstance(exc, httpx.HTTPStatusError):
            status = str(exc.response.status_code)
        else:
            status = type(exc).__name__
        self.call_log.append({
            "provider": provider, "op": op, "status": status,
            "ms": round((time.perf_counter() - t0) * 1000, 1),
        })

    def complete_structured(
        self, prompt: str, gemini_schema: dict, temperature: float = 0.0
    ) -> JsonResult:
        """Schema-constrained JSON at a fixed temperature, payload returned
        raw (the caller validates it). Gemini first, Groq on failure. Used by
        the evaluation baseline, not by the product pipeline."""
        self._reset_usage()
        errors: list[str] = []
        if self._gemini_key:
            try:
                return self._attempt("gemini", "structured",
                                     lambda: self._gemini_structured(prompt, gemini_schema, temperature))
            except Exception as exc:
                errors.append(f"gemini: {type(exc).__name__}")
        if self._groq_key:
            try:
                if self._gemini_key:
                    self.fallback_engaged = True
                return self._attempt("groq", "structured",
                                     lambda: self._groq_structured(prompt, temperature))
            except Exception as exc:
                errors.append(f"groq: {type(exc).__name__}")
        raise RuntimeError("no model provider succeeded: " + "; ".join(errors))

    def _gemini_structured(self, prompt: str, gemini_schema: dict, temperature: float) -> JsonResult:
        body = {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {
                "responseMimeType": "application/json",
                "responseSchema": gemini_schema,
                "temperature": temperature,
            },
        }
        resp = httpx.post(
            f"{GEMINI_URL}/{self._gemini_model}:generateContent",
            headers={"x-goog-api-key": self._gemini_key},
            json=body, timeout=max(self._timeout, 120.0),
        )
        resp.raise_for_status()
        data = resp.json()
        text = data["candidates"][0]["content"]["parts"][0]["text"]
        tokens_in, tokens_out = _gemini_usage(data.get("usageMetadata", {}))
        self.last_usage = Usage(tokens_in, tokens_out)
        self.last_model = data.get("modelVersion") or self._gemini_model
        return JsonResult(json.loads(text), self.last_model, "gemini", tokens_in, tokens_out)

    def _groq_structured(self, prompt: str, temperature: float) -> JsonResult:
        body = {
            "model": self._groq_model,
            "messages": [{"role": "user", "content": prompt}],
            "response_format": {"type": "json_object"},
            "temperature": temperature,
        }
        resp = httpx.post(
            GROQ_URL, headers={"Authorization": f"Bearer {self._groq_key}"},
            json=body, timeout=max(self._timeout, 120.0),
        )
        resp.raise_for_status()
        data = resp.json()
        usage = data.get("usage", {})
        tokens_in = int(usage.get("prompt_tokens", 0))
        tokens_out = int(usage.get("completion_tokens", 0))
        self.last_usage = Usage(tokens_in, tokens_out)
        self.last_model = data.get("model") or self._groq_model
        return JsonResult(
            json.loads(data["choices"][0]["message"]["content"]),
            self.last_model, "groq", tokens_in, tokens_out,
        )

    # -- Gemini ---------------------------------------------------------------

    def _gemini_json(self, prompt: str) -> JsonResult:
        url = f"{GEMINI_URL}/{self._gemini_model}:generateContent"
        body = {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {
                "responseMimeType": "application/json",
                # Ranking with one-line reasons needs no deliberation; the
                # default thinking budget costs 10+ seconds on 2.5 models.
                "thinkingConfig": _no_thinking(self._gemini_model),
            },
        }
        resp = httpx.post(
            url,
            headers={"x-goog-api-key": self._gemini_key},
            json=body,
            timeout=self._timeout,
        )
        resp.raise_for_status()
        data = resp.json()
        text = data["candidates"][0]["content"]["parts"][0]["text"]
        tokens_in, tokens_out = _gemini_usage(data.get("usageMetadata", {}))
        self.last_usage = Usage(tokens_in, tokens_out)
        self.last_model = data.get("modelVersion") or self._gemini_model
        return JsonResult(
            payload=_coerce_ranking_payload(json.loads(text)),
            model=self.last_model,
            provider="gemini",
            tokens_in=tokens_in,
            tokens_out=tokens_out,
        )

    def _gemini_stream(self, prompt: str) -> Iterator[str]:
        url = f"{GEMINI_URL}/{self._gemini_model}:streamGenerateContent?alt=sse"
        body = {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"thinkingConfig": _no_thinking(self._gemini_model)},
        }
        tokens_in = tokens_out = 0
        with httpx.stream(
            "POST",
            url,
            headers={"x-goog-api-key": self._gemini_key},
            json=body,
            timeout=self._timeout,
        ) as resp:
            resp.raise_for_status()
            for line in resp.iter_lines():
                if not line.startswith("data:"):
                    continue
                chunk = json.loads(line[5:].strip())
                usage = chunk.get("usageMetadata")
                if usage:
                    tokens_in, tokens_out = _gemini_usage(usage)
                if chunk.get("modelVersion"):
                    self.last_model = chunk["modelVersion"]
                for cand in chunk.get("candidates", ()):
                    for part in cand.get("content", {}).get("parts", ()):
                        text = part.get("text")
                        if text:
                            yield text
        self.last_usage = Usage(tokens_in, tokens_out)

    # -- Groq (OpenAI-compatible) ------------------------------------------------

    def _groq_json(self, prompt: str) -> JsonResult:
        body = {
            "model": self._groq_model,
            "messages": [{"role": "user", "content": prompt}],
            "response_format": {"type": "json_object"},
        }
        resp = httpx.post(
            GROQ_URL,
            headers={"Authorization": f"Bearer {self._groq_key}"},
            json=body,
            timeout=self._timeout,
        )
        resp.raise_for_status()
        data = resp.json()
        text = data["choices"][0]["message"]["content"]
        usage = data.get("usage", {})
        tokens_in = int(usage.get("prompt_tokens", 0))
        tokens_out = int(usage.get("completion_tokens", 0))
        self.last_usage = Usage(tokens_in, tokens_out)
        self.last_model = data.get("model") or self._groq_model
        return JsonResult(
            payload=_coerce_ranking_payload(json.loads(text)),
            model=self.last_model,
            provider="groq",
            tokens_in=tokens_in,
            tokens_out=tokens_out,
        )

    def _groq_stream(self, prompt: str) -> Iterator[str]:
        body = {
            "model": self._groq_model,
            "messages": [{"role": "user", "content": prompt}],
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        tokens_in = tokens_out = 0
        with httpx.stream(
            "POST",
            GROQ_URL,
            headers={"Authorization": f"Bearer {self._groq_key}"},
            json=body,
            timeout=self._timeout,
        ) as resp:
            resp.raise_for_status()
            for line in resp.iter_lines():
                if not line.startswith("data:"):
                    continue
                raw = line[5:].strip()
                if raw == "[DONE]":
                    break
                chunk = json.loads(raw)
                usage = chunk.get("usage")
                if usage:
                    tokens_in = int(usage.get("prompt_tokens", tokens_in))
                    tokens_out = int(usage.get("completion_tokens", tokens_out))
                if chunk.get("model"):
                    self.last_model = chunk["model"]
                for choice in chunk.get("choices", ()):
                    text = choice.get("delta", {}).get("content")
                    if text:
                        yield text
        self.last_usage = Usage(tokens_in, tokens_out)


def _no_thinking(model: str) -> dict:
    """Minimal thinking. Gemini 3.x rejects thinkingBudget (HTTP 400) and
    takes thinkingLevel; 2.x takes thinkingBudget=0."""
    if model.startswith("gemini-3"):
        return {"thinkingLevel": "minimal"}
    return {"thinkingBudget": 0}


def _gemini_usage(usage: dict) -> tuple[int, int]:
    """(input, output) tokens. Thinking tokens are billed as output, so they
    count as output here too."""
    return (
        int(usage.get("promptTokenCount", 0)),
        int(usage.get("candidatesTokenCount", 0))
        + int(usage.get("thoughtsTokenCount", 0)),
    )


def _coerce_ranking_payload(parsed: Any) -> Any:
    """The Selector expects a list of objects. Gemini's JSON mime type can
    return a bare array; Groq's json_object mode wraps it in an object.
    Unwrap the first list value when needed."""
    if isinstance(parsed, list):
        return parsed
    if isinstance(parsed, dict):
        for value in parsed.values():
            if isinstance(value, list):
                return value
    return parsed


def from_env() -> Optional[ModelProvider]:
    """Provider from GEMINI_API_KEY / GROQ_API_KEY, or None when keyless —
    the caller then uses heuristic ranking and template narration."""
    gemini = _env("GEMINI_API_KEY")
    groq = _env("GROQ_API_KEY")
    if not gemini and not groq:
        return None
    return ModelProvider(
        gemini_key=gemini,
        groq_key=groq,
        gemini_model=_env("GEMINI_MODEL") or DEFAULT_GEMINI_MODEL,
        groq_model=_env("GROQ_MODEL") or DEFAULT_GROQ_MODEL,
    )
