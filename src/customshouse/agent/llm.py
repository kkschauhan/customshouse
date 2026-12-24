"""One client for every model with an OpenAI-style endpoint, local or hosted."""

from __future__ import annotations

import asyncio
import json
import os
import re
from dataclasses import dataclass, field
from typing import Any

import httpx

PROVIDERS: dict[str, tuple[str, str | None]] = {
    "ollama": ("http://localhost:11434/v1", None),
    "llamacpp": ("http://localhost:8080/v1", None),
    "gemini": ("https://generativelanguage.googleapis.com/v1beta/openai", "GEMINI_API_KEY"),
    "groq": ("https://api.groq.com/openai/v1", "GROQ_API_KEY"),
    "openrouter": ("https://openrouter.ai/api/v1", "OPENROUTER_API_KEY"),
    "openai": ("https://api.openai.com/v1", "OPENAI_API_KEY"),
}


class ModelError(RuntimeError):
    pass


@dataclass
class LLM:
    model: str
    base_url: str
    api_key: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)
    timeout: float = 600
    calls: int = 0
    tokens: int = 0

    @classmethod
    def from_spec(cls, spec: str, base_url: str | None = None) -> LLM:
        """`ollama/qwen3.5:4b`, `gemini/<model>`, or any name plus an explicit base URL."""
        provider, _, model = spec.partition("/")
        if base_url:
            return cls(spec, base_url, os.environ.get("CUSTOMSHOUSE_API_KEY"), _extra())
        if provider not in PROVIDERS or not model:
            raise ModelError(f"use provider/model with one of: {', '.join(PROVIDERS)}")
        url, key_name = PROVIDERS[provider]
        key = os.environ.get(key_name) if key_name else None
        if key_name and not key:
            raise ModelError(f"set {key_name} to use {provider}")
        extra = _extra()
        if provider == "ollama":
            extra.setdefault("reasoning_effort", "none")
        elif provider == "llamacpp":
            extra.setdefault("chat_template_kwargs", {"enable_thinking": False})
        return cls(model, url, key, extra)

    async def ask(self, messages: list[dict[str, str]], schema: dict[str, Any]) -> dict[str, Any]:
        """One JSON object back, or a ModelError after three tries."""
        body = {
            "model": self.model,
            "messages": messages,
            "temperature": 0,
            "max_tokens": 1000,
            "response_format": {"type": "json_schema", "json_schema": {"name": "step", "schema": schema}},
            **self.extra,
        }
        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}
        problem = ""
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            for attempt in range(4):
                try:
                    r = await client.post(f"{self.base_url}/chat/completions", json=body, headers=headers)
                except httpx.HTTPError as e:
                    problem = f"can't reach {self.base_url}: {type(e).__name__}"
                    await asyncio.sleep(attempt)
                    continue
                if r.status_code == 400 and "response_format" in body:
                    # Some free endpoints don't take a schema. The prompt describes the shape as well.
                    body["response_format"] = {"type": "json_object"}
                    problem = r.text[:300]
                    if attempt:
                        del body["response_format"]
                    continue
                if r.status_code in {429, 500, 502, 503}:
                    problem = f"{r.status_code} from the provider"
                    after = r.headers.get("retry-after", "")
                    await asyncio.sleep(min(float(after) if after.isdigit() else 5 * 2**attempt, 60))
                    continue
                if r.status_code != 200:
                    raise ModelError(f"{r.status_code}: {r.text[:300]}")
                data = r.json()
                self.calls += 1
                self.tokens += int((data.get("usage") or {}).get("total_tokens") or 0)
                if (found := extract_json(data["choices"][0]["message"].get("content") or "")) is not None:
                    return found
                problem = "the reply was not JSON"
        raise ModelError(problem)


def _extra() -> dict[str, Any]:
    extra = json.loads(os.environ.get("CUSTOMSHOUSE_MODEL_OPTIONS", "{}"))
    return extra if isinstance(extra, dict) else {}


def extract_json(text: str) -> dict[str, Any] | None:
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL)
    decoder = json.JSONDecoder()
    for match in re.finditer(r"\{", text):
        try:
            value, _ = decoder.raw_decode(text[match.start() :])
        except ValueError:
            continue
        if isinstance(value, dict):
            return value
    return None
