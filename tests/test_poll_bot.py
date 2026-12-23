"""Regression: poll_bot votes keep labels and bold text intact."""
from pathlib import Path

from playground import Session, dispatch_click, dispatch_command, run_script, state

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"


async def test_vote_with_em_dash_in_label_keeps_bold_and_counts():
    session = Session("poll-test")
    await run_script(session, (SCRIPTS / "poll_bot.py").read_text(encoding="utf-8"))
    await dispatch_command(session, "poll", {"question": "Lunch?", "options": "Up — good, Down"})
    message = state(session)["messages"][0]
    for value in ("0", "1", "1"):
        await dispatch_click(session, message["id"], "vote", [value])
    snapshot = state(session)
    errors = [event for event in snapshot.get("events", []) if event.get("cls") == "error"]
    assert errors == [], errors
    embed = snapshot["messages"][0]["embeds"][0]
    assert embed["description"] == "**0.** Up — good — 1 vote\n**1.** Down — 2 votes"
    assert embed["footer"]["text"] == "Total: 3"
