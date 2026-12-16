"""A model that keeps the connection open without answering must not hang a sync."""
import asyncio
from types import SimpleNamespace

import pytest

from tg_brain import llm


class _HangingThenOk:
    def __init__(self, hangs: int):
        self.hangs = hangs
        self.calls = 0

    async def generate_content(self, **kwargs):
        self.calls += 1
        if self.calls <= self.hangs:
            await asyncio.sleep(3600)  # Gemini under high demand: no answer, no error
        return SimpleNamespace(text="TL;DR: ok")


def _gemini(models) -> llm.GeminiSummarizer:
    g = llm.GeminiSummarizer.__new__(llm.GeminiSummarizer)
    g._client = SimpleNamespace(aio=SimpleNamespace(models=models))
    g.model, g.name, g.retry_delay = "test", "gemini:test", 0.0
    return g


async def test_hung_call_times_out_and_is_retried(monkeypatch):
    monkeypatch.setattr(llm, "LLM_CALL_TIMEOUT", 0.05)
    models = _HangingThenOk(hangs=2)
    text = await asyncio.wait_for(_gemini(models).summarize("Chat", "2026-12-16", "a: hi"), 5)
    assert text == "TL;DR: ok" and models.calls == 3


async def test_model_that_never_answers_gives_llm_error(monkeypatch):
    monkeypatch.setattr(llm, "LLM_CALL_TIMEOUT", 0.05)
    models = _HangingThenOk(hangs=99)
    with pytest.raises(llm.LLMError, match="TimeoutError"):
        await asyncio.wait_for(_gemini(models).summarize("Chat", "2026-12-16", "a: hi"), 5)
    assert models.calls == 6
