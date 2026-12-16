"""`tgbrain check` must explain a missing model in one line, not crash with a traceback."""
from types import SimpleNamespace

import pytest

import tg_brain.cli as cli
from tg_brain.config import Settings


class _Pager:
    def __init__(self, items):
        self.items = items

    def __aiter__(self):
        async def gen():
            for i in self.items:
                yield i
        return gen()


class _FakeClient:
    def __init__(self, api_key):
        async def _list():
            return _Pager([SimpleNamespace(name=f"models/{n}", supported_actions=["generateContent"])
                           for n in ("gemini-2.5-flash", "gemini-2.5-flash-lite", "gemini-3.5-flash", "gemini-3.5-flash-lite")])
        self.aio = SimpleNamespace(models=SimpleNamespace(list=_list))


@pytest.fixture
def fake_genai(monkeypatch, tmp_path):
    import google.genai as genai

    monkeypatch.setattr(genai, "Client", _FakeClient)

    def settings(model):
        return Settings(data_dir=tmp_path, gemini_api_key="k", gemini_model=model)
    return settings


class _Boom:
    name = "gemini:test"

    def __init__(self, msg):
        self.msg = msg

    async def summarize(self, *a):
        raise RuntimeError(self.msg)


async def test_listed_but_refused_model_gives_one_line_and_fix(monkeypatch, fake_genai, capsys):
    """Listed model that Google refuses (e.g. closed to new users): readable error + fix."""
    monkeypatch.setattr(cli, "load_settings", lambda: fake_genai("gemini-2.5-flash-lite"))
    monkeypatch.setattr("tg_brain.llm.make_summarizer",
                        lambda s: _Boom("404 model is no longer available to new users"))
    await cli._check()
    out = capsys.readouterr().out
    assert "-> listed" in out
    assert "FAILED: 404 model is no longer available to new users" in out
    assert "GEMINI_MODEL=gemini-3.5-flash-lite" in out
    assert "Traceback" not in out


async def test_unlisted_model_is_reported(monkeypatch, fake_genai, capsys):
    monkeypatch.setattr(cli, "load_settings", lambda: fake_genai("gemini-flash-lite-latest"))
    monkeypatch.setattr("tg_brain.llm.make_summarizer", lambda s: _Boom("404 NOT_FOUND"))
    await cli._check()
    out = capsys.readouterr().out
    assert "NOT listed" in out and "GEMINI_MODEL=gemini-3.5-flash-lite" in out


async def test_working_model_ok(monkeypatch, fake_genai, capsys):
    monkeypatch.setattr(cli, "load_settings", lambda: fake_genai("gemini-3.5-flash-lite"))

    class Ok:
        name = "gemini:gemini-3.5-flash-lite"

        async def summarize(self, *a):
            return "**TL;DR** ship Friday"
    monkeypatch.setattr("tg_brain.llm.make_summarizer", lambda s: Ok())
    await cli._check()
    out = capsys.readouterr().out
    assert "Test summary OK" in out and "Fix:" not in out
