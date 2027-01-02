#!/usr/bin/env python3
"""Vault Q&A: privacy, no-hit short-circuit, expansion fallback, sources, timeouts, memory.

No network: chat() is faked (every prompt is recorded) and litellm_acompletion is mocked.

Run:
    cd TelegramAgent/bot && .venv/bin/python tests/test_vault_qa.py
"""
import asyncio
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

_TMP = Path(tempfile.mkdtemp(prefix="vault-qa-test-"))
os.environ.update({
    "TELEGRAM_BOT_TOKEN": "test:token",
    "AGENT_CONFIG_PATH": str(_TMP / "config.json"),
    "NOTE_INDEX_PATH": str(_TMP / "notes.db"),
    "OBSIDIAN_VAULT_PATH": str(_TMP / "vault"),
    "DEDUP_DB_PATH": str(_TMP / "agent.db"),
    "ASK_PRIVATE_FOLDERS": "Finance,Personal",
    "GEMINI_API_KEY": "x",
    "LLM_MODEL": "gemini/gemini-4-hydrogen",
    "LLM_FALLBACKS": "",
    "LLM_PAID_DAILY_LIMIT": "0",
})
for k in ("GROQ_API_KEY", "ZAI_API_KEY", "OPENROUTER_API_KEY", "OLLAMA_HOST",
          "LLM_FREE_MODELS", "ZHIPU_API_KEY"):
    os.environ.pop(k, None)

import llm.provider as prov  # noqa: E402
from llm import vault_qa  # noqa: E402
from llm.errors import classify_error  # noqa: E402
from llm.health import HEALTH  # noqa: E402
from storage import note_index  # noqa: E402

PASS, FAIL = "✅", "❌"
results = []


def check(name, cond):
    results.append((name, bool(cond)))
    print(f"{PASS if cond else FAIL} {name}")


def run(coro):
    return asyncio.run(coro)


PRIVATE_TITLES = ("Bank Secret", "FM Private Habits", "Tagged Private Habits")
PRIVATE_BITS = PRIVATE_TITLES + ("1234-5678", "Finance/bank.md", "fm-private.md", "tagged.md")


def _populate():
    notes = {
        "Books/habits.md": "---\ntitle: Habits\ntags: [habit]\n---\n\nAtomic habits are small routines.",
        "Books/routines.md": "---\ntitle: Routines\n---\n\nMorning routines build habits over time.",
        "Finance/bank.md": "---\ntitle: Bank Secret\n---\n\nMy habits with account 1234-5678.",
        "Books/fm-private.md": "---\ntitle: FM Private Habits\nprivate: true\n---\n\nHabits diary, very private.",
        "Books/tagged.md": "---\ntitle: Tagged Private Habits\ntags: [private]\n---\n\nHabits and secrets.",
    }
    for rel, text in notes.items():
        note_index.index_note(rel, text, 1.0, len(text))


class FakeChat:
    """Records (system, user, timeout) of every call; expansion calls are told apart by system."""

    def __init__(self, expansion='["habits", "routines"]', reply="Small routines help [1]."):
        self.expansion, self.reply = expansion, reply
        self.calls = []

    async def __call__(self, system, user, max_tokens=8192, *, max_wait=0.0, timeout=None):
        self.calls.append({"system": system, "user": user, "timeout": timeout,
                           "expansion": system.startswith("You extract search keywords")})
        if self.calls[-1]["expansion"]:
            if isinstance(self.expansion, Exception):
                raise self.expansion
            return self.expansion, {"model": "fake/m"}
        return self.reply, {"model": "fake/m"}

    def answer_calls(self):
        return [c for c in self.calls if not c["expansion"]]

    def all_text(self):
        return "\n".join(c["system"] + "\n" + c["user"] for c in self.calls)


def test_privacy():
    fake = FakeChat()
    hist = [{"question": "what about habits?", "answer": "Public earlier answer."}]
    with patch.object(vault_qa, "chat", fake):
        res = run(vault_qa.answer("what are my habits and routines", history=hist))
    blob = fake.all_text()
    check("private notes (folder/frontmatter/tag) never in any prompt",
          not any(bit in blob for bit in PRIVATE_BITS))
    check("public excerpt reaches the prompt", "Atomic habits" in blob)
    check("history passed through into the prompt", "Public earlier answer." in blob)
    check("private titles returned separately",
          set(res["private_titles"]) == set(PRIVATE_TITLES))
    check("private_note line present", "not sent to an AI model" in res.get("private_note", ""))
    check("answer call used timeout=30", fake.answer_calls()[0]["timeout"] == 30)
    check("model reported", res["model"] == "fake/m" and res["found"])

    # follow-up chain: history built from stored public answers never holds private text
    mem = vault_qa.AskMemory()
    mem.remember(1, 10, "what are my habits and routines", res["answer"])
    fake2 = FakeChat()
    with patch.object(vault_qa, "chat", fake2):
        run(vault_qa.answer("and more?", history=mem.get_history(1, 10)))
    check("follow-up prompts contain no private text",
          not any(bit in fake2.all_text() for bit in PRIVATE_BITS))


def test_no_hits():
    fake = FakeChat(expansion="[]")
    with patch.object(vault_qa, "chat", fake):
        res = run(vault_qa.answer("zzzqqqxxx"))
    check("no hits: answering LLM never called", len(fake.answer_calls()) == 0)
    check("no hits: says nothing found", "nothing relevant" in res["answer"] and not res["found"])

    # only private hits: still no answering call, titles listed separately
    fake = FakeChat(expansion='["diary"]')
    with patch.object(vault_qa, "chat", fake):
        res = run(vault_qa.answer("diary"))
    check("only-private hits: no answering call, title listed",
          len(fake.answer_calls()) == 0 and "FM Private Habits" in res["private_titles"])


def test_expansion_fallback():
    for label, exp in (("bad JSON", "not json at all"), ("non-string list", "[1, 2]"),
                       ("exception", RuntimeError("boom"))):
        fake = FakeChat(expansion=exp)
        with patch.object(vault_qa, "chat", fake):
            res = run(vault_qa.answer("what are my habits"))
        check(f"expansion {label}: falls back to question words, answer works",
              res["found"] and len(fake.answer_calls()) == 1)
    with patch.object(vault_qa, "chat", FakeChat(expansion="x")):
        terms = run(vault_qa.expand_query("What are the habits of routines"))
    check("fallback terms drop stopwords/short words", terms == ["habits", "routines"])
    with patch.object(vault_qa, "chat", FakeChat(expansion='["habits", "rotina diaria"]')):
        terms = run(vault_qa.expand_query("habits"))
    check("own words kept, deduped, phrases split", terms == ["habits", "rotina", "diaria"])


def test_sources():
    fake = FakeChat(reply="Only this one [1].")
    with patch.object(vault_qa, "chat", fake):
        res = run(vault_qa.answer("habits routines"))
    check("sources: only cited numbers", [s["n"] for s in res["sources"]] == [1])
    fake = FakeChat(reply="No citations here.")
    with patch.object(vault_qa, "chat", fake):
        res = run(vault_qa.answer("habits routines"))
    check("sources: none cited => all excerpts used",
          len(res["sources"]) >= 2 and all({"n", "title", "path"} <= set(s) for s in res["sources"]))
    check("sources never include private notes",
          not any(s["title"] in PRIVATE_TITLES for s in res["sources"]))


# ------------------------------------------------ timeout vs transient retry ---
class ApiErr(Exception):
    def __init__(self, msg, status=None):
        super().__init__(msg)
        self.status_code = status


class Timeout(Exception):
    pass


class FakeLLM:
    def __init__(self, script):
        self.script = {k: list(v) for k, v in script.items()}
        self.calls = []

    async def __call__(self, model, system, user, max_tokens, timeout=None):
        self.calls.append((model, timeout))
        outcomes = self.script.get(model) or ["ok from " + model]
        out = outcomes.pop(0) if len(outcomes) > 1 else outcomes[0]
        if isinstance(out, Exception):
            raise out
        return out, {"total_tokens": 1}


async def _noop_refresh():
    return None


async def _no_sleep(_s):
    return None


def _setup_chain():
    HEALTH.reset()
    HEALTH.clock = __import__("time").monotonic
    prov._set_catalog({"gemini": ["gemini/gemini-4-hydrogen", "gemini/gemini-helium"]}, {})
    prov.set_current_model("gemini/gemini-4-hydrogen")


def test_timeout_no_retry():
    first = "gemini/gemini-4-hydrogen"
    with patch.object(prov, "_maybe_refresh_catalog", _noop_refresh), \
            patch("asyncio.sleep", _no_sleep):
        _setup_chain()
        fake = FakeLLM({first: [Timeout("Request timed out")]})
        with patch.object(prov, "litellm_acompletion", fake):
            _t, meta = run(prov.chat("sys", "hi", max_tokens=500, timeout=12))
        check("timeout: same model called only once", [m for m, _ in fake.calls].count(first) == 1)
        check("timeout: next model answers", meta["model"] != first)
        check("timeout value passed through", fake.calls[0][1] == 12)

        _setup_chain()
        fake = FakeLLM({first: [ApiErr("service unavailable", 503), "second try"]})
        with patch.object(prov, "litellm_acompletion", fake):
            text, meta = run(prov.chat("sys", "hi", max_tokens=500))
        check("ordinary transient error still retried once",
              text == "second try" and [m for m, _ in fake.calls].count(first) == 2)
    check("classify_error flags timeouts", classify_error(Timeout("Request timed out")).timeout
          and classify_error(asyncio.TimeoutError()).timeout
          and not classify_error(ApiErr("service unavailable", 503)).timeout)
    prov.set_current_model("gemini/gemini-4-hydrogen")


def test_memory_and_routing():
    mem = vault_qa.AskMemory(maxlen=50)
    mem.remember(7, 1, "q1", "a1")
    mem.remember(7, 2, "q2", "a2", prev=(7, 1))
    mem.remember(7, 3, "q3", "a3", prev=(7, 2))
    mem.remember(7, 4, "q4", "a4", prev=(7, 3))
    check("reply to remembered /ask message => follow-up path", mem.lookup(7, 3) is not None)
    check("plain text / unknown reply => note path", mem.lookup(7, 99) is None
          and mem.lookup(8, 3) is None)
    hist = mem.get_history(7, 4, turns=3)
    check("history: last 3 turns, oldest first", [h["question"] for h in hist] == ["q2", "q3", "q4"])
    check("history holds only question+answer", all(set(h) == {"question", "answer"} for h in hist))
    for i in range(100, 160):
        mem.remember(1, i, "q", "a")
    check("memory bounded to 50, oldest evicted",
          len(mem._d) == 50 and mem.lookup(7, 1) is None and mem.lookup(1, 159) is not None)


def test_review_fixes():
    """Follow-up topic, reply routing in handle_text, hyphens, acronyms, crowding."""
    from types import SimpleNamespace as NS

    import bot

    def put(path, body, title):
        note_index.index_note(path, f"---\ntitle: {title}\n---\n{body}", 1.0, len(body))

    put("AI Tools/host.md", "Run a self-hosted zebrafish server for AI work.", "Hosting")
    check("hyphenated word matches", any(h["title"] == "Hosting" for h in note_index.search(["self-hosted"])))
    check("multi-word folder filter", all(
        any(h["title"] == "Hosting" for h in note_index.search(["zebrafish"], f))
        for f in ("ai-tools", "AI_Tools", "AI Tools")))
    check("acronyms kept, short noise dropped", vault_qa._words("is AI ok for UI in self-hosted S3")
          == ["AI", "UI", "self-hosted", "S3"])

    for i in range(12):
        put(f"Finance/q{i}.md", "quokka quokka quokka SECRETBALANCE", f"Quokka private {i}")
    put("Books/q.md", "a longer public text that mentions one quokka only once among many words", "Public quokka")
    prompts = []

    async def fake_chat(system, user, **kw):
        prompts.append(user)
        return ("[]" if "JSON list" in system else "ok [1]"), {"model": "m"}

    with patch.object(vault_qa, "chat", fake_chat):
        res = asyncio.run(vault_qa.answer("quokka"))
        check("private notes don't crowd out public ones",
              [x["title"] for x in res["sources"]] == ["Public quokka"] and res["private_titles"])
        res = asyncio.run(vault_qa.answer(
            "explain that more", history=[{"question": "zebrafish hosting", "answer": "x"}]))
        check("follow-up searches with the previous topic", any(x["title"] == "Hosting" for x in res["sources"]))
        check("private text in no prompt", not any("SECRETBALANCE" in x for x in prompts))

    ex = vault_qa._excerpts([{"title": "A", "path": "a.md", "body": "one"}, {"title": "B", "path": "b.md", "body": "two"},
                             {"title": "A", "path": "a.md", "body": "three"}])
    check("one number per note", [e["n"] for e in ex] == [1, 2] and "one" in ex[0]["text"] and "three" in ex[0]["text"])
    check("Markdown emphasis removed", vault_qa._plain("## T\n**bold** #ff0000 2*3") == "T\nbold #ff0000 2*3")

    check("question language", [vault_qa._language(q) for q in (
        "What is my favourite recipe?", "O que guardei sobre segurança?", "docker backups")]
        == ["English", "Portuguese", ""])

    # Routing through the real handler
    asked, queued, sent_id = [], [], [500]

    async def reply_text(text, **kw):
        sent_id[0] += 1

        async def edit_text(t, **k):
            return None
        return NS(message_id=sent_id[0], edit_text=edit_text)

    def msg(text, reply_to=None):
        m = NS(text=text, reply_text=reply_text, message_id=1,
               reply_to_message=NS(message_id=reply_to) if reply_to else None)
        return NS(message=m, effective_chat=NS(id=7), effective_user=NS(id=7))

    async def fake_answer(q, folder_filter=None, history=None, mode="ask"):
        asked.append((q, history))
        return {"answer": vault_qa.NOT_FOUND, "sources": [], "private_titles": ["T"], "found": False}

    def fake_add(*a, **k):
        queued.append(a)
        return 1

    ctx = NS(user_data={}, bot_data={}, args=[])
    with patch.object(vault_qa, "answer", fake_answer), patch.object(bot, "pending_add", fake_add):
        asyncio.run(bot._ask_run(msg("x"), "first question", None, "ask", context=ctx))
        asyncio.run(bot.handle_text(msg("and then?", reply_to=sent_id[0]), ctx))
        check("reply to an answer is a follow-up, even after 'nothing found'",
              len(asked) == 2 and asked[1][1][0]["question"] == "first question" and not queued)
        asyncio.run(bot.handle_text(msg("a plain thought", reply_to=3), ctx))
        check("reply to any other message is still a note", len(asked) == 2 and len(queued) == 1)
        asyncio.run(bot.handle_text(msg("another thought"), ctx))
        check("plain text is still a note", len(asked) == 2 and len(queued) == 2)


def main():
    _populate()
    check("index populated", note_index.note_count() == 5)
    test_privacy()
    test_no_hits()
    test_expansion_fallback()
    test_sources()
    test_timeout_no_retry()
    test_memory_and_routing()
    test_review_fixes()
    print(f"\n{sum(1 for _, ok in results if ok)}/{len(results)} checks passed")
    return 0 if all(ok for _, ok in results) else 1


if __name__ == "__main__":
    sys.exit(main())
