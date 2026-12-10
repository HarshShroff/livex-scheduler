"""Thin LLM boundary so the agent can be tested with a scripted fake."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol


@dataclass
class LLMReply:
    content: list[dict]   # [{"type":"text","text":..} | {"type":"tool_use","id":..,"name":..,"input":{..}}]
    stop_reason: str


class LLM(Protocol):
    def complete(self, system: str, messages: list[dict], tools: list[dict]) -> LLMReply: ...


class AnthropicLLM:
    def __init__(self, api_key: str, model: str, max_tokens: int = 1500):
        import anthropic  # imported lazily so tests do not need a key
        self._anthropic = anthropic
        self.client = anthropic.Anthropic(api_key=api_key, max_retries=2, timeout=60.0)
        self.model = model
        self.max_tokens = max_tokens

    def complete(self, system: str, messages: list[dict], tools: list[dict]) -> LLMReply:
        r = self.client.messages.create(
            model=self.model,
            max_tokens=self.max_tokens,
            system=[{"type": "text", "text": system}],
            tools=tools,
            messages=messages,
        )
        blocks: list[dict] = []
        for b in r.content:
            if b.type == "text":
                blocks.append({"type": "text", "text": b.text})
            elif b.type == "tool_use":
                blocks.append({"type": "tool_use", "id": b.id, "name": b.name, "input": dict(b.input)})
        return LLMReply(content=blocks, stop_reason=r.stop_reason or "end_turn")
