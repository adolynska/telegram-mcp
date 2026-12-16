"""A model sometimes drops a letter of another script into a word ("Проדужити").
Such answers are asked again instead of being written to the sheet."""
import asyncio

import pytest

from tg_brain.llm import _Base
from tg_brain.tasks import GarbledAnswer, has_garbled_word, parse_json_tasks, repair_garbled


def test_detects_foreign_letter_inside_a_word():
    assert has_garbled_word("Проדужити договір з підрядником")
    assert has_garbled_word("перевірити субтиt年ри")
    assert not has_garbled_word("Продовжити договір з підрядником по озвученню")
    assert not has_garbled_word("Check CPI report, звіт до п'ятниці, 3 креативи")
    assert not has_garbled_word("")
    # written that way in the chat itself: not the model's fault, left alone
    assert not has_garbled_word("Проדужити", source="#1 10:00 Anna: проדужити")


def test_repair_puts_back_the_word_from_the_chat():
    src = "#1 10:00 Anna: Треба продовжити договір з підрядником по озвученню"
    assert repair_garbled("Проדужити договір", src) == "Продовжити договір"


def test_garbled_task_json_is_rejected_so_the_model_is_asked_again():
    with pytest.raises(GarbledAnswer):
        parse_json_tasks('{"tasks": [{"task": "Проדужити договір", "owner": null}]}')
    assert parse_json_tasks('{"tasks": [{"task": "Продовжити договір", "owner": null}]}')[0]["task"]


class _Scripted(_Base):
    name = "scripted"
    retry_delay = 0.0

    def __init__(self, answers):
        self.answers = list(answers)
        self.calls = 0

    async def _complete(self, prompt, system=None, json_mode=False):
        self.calls += 1
        return self.answers.pop(0)


def test_garbled_tasks_are_asked_again_and_the_clean_answer_is_kept():
    llm = _Scripted(['{"tasks": [{"task": "Проדужити договір"}]}',
                     '{"tasks": [{"task": "Продовжити договір"}]}'])
    tasks = asyncio.run(llm.extract_tasks("Ops sync", "2026-12-16", "#1 10:00 Anna: Треба продовжити договір"))
    assert llm.calls == 2 and tasks[0]["task"] == "Продовжити договір"


def test_garbled_summary_is_asked_again():
    llm = _Scripted(["**TL;DR**\nОбговорено проדовження договору.",
                     "**TL;DR**\nОбговорено продовження договору."])
    text = asyncio.run(llm.summarize("Ops sync", "2026-12-16", "#1 10:00 Anna: Треба продовжити договір"))
    assert llm.calls == 2 and "ד" not in text


def test_garbled_twice_is_mended_from_the_chat_text():
    bad = '{"tasks": [{"task": "Проדужити договір з підрядником"}]}'
    llm = _Scripted([bad, bad])
    tasks = asyncio.run(llm.extract_tasks(
        "Ops sync", "2026-12-16", "#1 10:00 Anna: Треба продовжити договір з підрядником"))
    assert llm.calls == 2 and tasks[0]["task"] == "Продовжити договір з підрядником"
