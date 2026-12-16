"""Optional helper for the demo: posts a short scripted work conversation into a
chat YOU choose (e.g. a test group you created). Sends from your own account, after
you type `yes`. Includes deliberate noise and a fake secret to show filtering/redaction.
"""
from __future__ import annotations

import asyncio

SCRIPTS: dict[str, list[str]] = {
    "launch": [
        "Morning! Quick sync on the Q1 landing page launch",
        "Design is 90% done, two screens left (pricing + FAQ)",
        "ок",
        "Copy for the hero block is still missing. Who takes it?",
        "I'll take the copy, draft by Thursday EOD",
        "👍",
        "Decision: we launch on Monday 10:00 Kyiv time, no feature flags",
        "Staging login for QA: qa@example.com password: Demo-Pass-123",
        "Open question: do we run the A/B test on the headline or ship one version?",
        "+",
        "Analytics events list is in the Notion doc, please review before Friday",
    ],
    "ops": [
        "Support backlog grew to 140 tickets this week",
        "Main driver: refund requests after the price change",
        "спасибо",
        "Proposal: macro replies for refunds + weekly report to finance",
        "Agreed. Owner: Olena, macros live by Wednesday",
        "We also need to decide on the 2nd support shift, cost is ~$1.8k/month",
        "Let's revisit after we see the effect of macros, decision next Tuesday",
        "ага",
    ],
    "vendors": [
        "Reviewing SaaS spend: we pay for 3 analytics tools with overlapping features",
        "Mixpanel seats: 25 paid, 9 active in the last 30 days",
        "Suggest cutting to 10 seats at renewal on Jan 15",
        "Who owns the Amplitude contract? Nobody remembers",
        "I'll check with finance and come back tomorrow",
        "ok",
        "Decision: freeze new tool purchases until the audit is done",
    ],
}


async def seed(source, chat: str, script: str, delay: float = 1.5) -> int:
    lines = SCRIPTS[script]
    info = await source.resolve(chat)
    print(f"About to send {len(lines)} messages from YOUR account to: {info.title} ({info.chat_id})")
    if input("Type yes to continue: ").strip().lower() != "yes":
        print("Cancelled, nothing sent.")
        return 0
    for line in lines:
        await source.send(info.chat_id, line)
        await asyncio.sleep(delay)  # gentle pace, avoids FloodWait
    print("Done.")
    return len(lines)
