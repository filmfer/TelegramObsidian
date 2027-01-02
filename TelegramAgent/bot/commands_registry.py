"""The bot's commands, in one place: /help, Telegram's command menu and the handler table.

Sections are listed in display order; commands are alphabetical inside each one.
"""
from typing import NamedTuple, Optional, Tuple


class Command(NamedTuple):
    name: str
    section: str
    description: str
    usage: str
    example: str
    aliases: Tuple[str, ...] = ()


SECTIONS = {
    "create": "📝 Create notes",
    "search": "🔎 Search your notes",
    "care": "🛠 Maintenance",
    "help": "❓ Help",
}

DETAIL_ALIASES = ("summarize", "detailed", "precise", "raw", "book", "handwritten")
# /start works like any command but is neither in the menu nor an "older name".
HIDDEN = {"start": "help"}

COMMANDS = (
    Command("detail", "create", "Choose how detailed your notes are",
            "/detail [level]", "/detail precise", DETAIL_ALIASES),
    Command("learn", "create", "Teach me your handwriting",
            "Photo with caption /learn, then send the correct text", "/learn"),
    Command("queue", "create", "See and process waiting texts and audios",
            "/queue", "/queue"),
    Command("research", "create", "Research a topic on the web into a cited note",
            "/research <topic>", "/research linux hardening"),
    Command("text", "create", "Make one note from queued text messages",
            "/text", "/text"),
    Command("voice", "create", "Make one note from queued audios",
            "/voice (or as the caption of an audio)", "/voice", ("audio",)),
    Command("ask", "search", "Ask a question about your notes",
            "/ask [#Folder] <question>", "/ask #Books what did I save about habits"),
    Command("colors", "search", "Palettes, fonts and design ideas from your notes",
            "/colors [#Folder] <style>", "/colors dark minimal dashboard"),
    Command("dashboard", "search", "Rebuild the Recent Notes page in your vault",
            "/dashboard", "/dashboard"),
    Command("find", "search", "Search your notes by words, without AI",
            "/find [#Folder] <words>", "/find docker backup"),
    Command("tools", "search", "Tools, apps and links saved in your notes",
            "/tools [#Folder] <need>", "/tools screenshot annotation"),
    Command("export", "care", "Copy the whole vault to the server's own disk",
            "/export", "/export"),
    Command("models", "care", "Show and choose the AI model",
            "/models", "/models"),
    Command("organize", "care", "Merge small category folders",
            "/organize [preview]", "/organize preview"),
    Command("status", "care", "Check vault, Drive, disk, queue and AI",
            "/status", "/status", ("disk", "syncstatus", "vault", "vaultsync")),
    Command("help", "help", "List commands, or explain one",
            "/help [command]", "/help ask"),
)

_FOOTER = (
    "📎 What you can send\n"
    "• Documents: PDF, DOCX, XLSX, TXT, MD, JSON, CSV, EML\n"
    "• E-books: EPUB, MOBI, AZW, DJVU, FB2, LIT\n"
    "• Links, including social posts (all their images are read)\n"
    "• YouTube links, and videos up to 20 MB\n"
    "• Photos and screenshots (caption /image for detailed analysis)\n"
    "• Text messages (queued for /text)\n"
    "• Voice and audio messages (queued for /voice)\n\n"
    "Add --force to a caption or message to save something that was already saved.\n"
    "/help <command> shows how to use one."
)


def find_command(name: str) -> Optional[Command]:
    """Look a command up by name or alias ('/Ask' works too)."""
    name = name.lstrip("/").lower()
    name = HIDDEN.get(name, name)
    return next((c for c in COMMANDS if name == c.name or name in c.aliases), None)


def help_text() -> str:
    lines = ["🤖 Obsidian Knowledge Agent — commands"]
    for key, title in SECTIONS.items():
        lines += ["", title]
        lines += [f"/{c.name} — {c.description}" for c in COMMANDS if c.section == key]
    older = " ".join(f"/{a}" for c in COMMANDS for a in c.aliases)
    return "\n".join(lines + ["", f"Older names still work: {older}", "", _FOOTER])


def command_help(name: str) -> str:
    cmd = find_command(name)
    if cmd is None:
        return f"I don't know a command called “{name[:40]}”. Send /help to see them all."
    lines = [f"/{cmd.name} — {cmd.description}", f"Usage: {cmd.usage}", f"Example: {cmd.example}"]
    if cmd.aliases:
        lines.append("Also: " + " ".join(f"/{a}" for a in cmd.aliases))
    return "\n".join(lines)
