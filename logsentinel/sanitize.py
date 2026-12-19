"""Clean text that came from the server before it is shown or sent anywhere.

Everything read from a log or crash report is untrusted. These helpers strip
terminal codes, remove IP addresses and coordinates, and make text safe to put
into a Discord message or a model prompt.
"""
from __future__ import annotations

import re

ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b[@-_]|\x1b")
CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

# "name[/203.0.113.11:60143] logged in", also the IPv6 form.
BRACKET_ADDR_RE = re.compile(r"\[/[0-9A-Fa-f:.%\[\]]+(?::\d{1,5})?\]")
SLASH_IPV6_RE = re.compile(r"/\[?[0-9A-Fa-f]{0,4}(?::[0-9A-Fa-f]{0,4}){2,7}\]?(?::\d{1,5})?")
# Four dotted numbers that are not part of a longer version string.
IPV4_RE = re.compile(
    r"(?<![\d.])/?(?:(?:25[0-5]|2[0-4]\d|1?\d?\d)\.){3}(?:25[0-5]|2[0-4]\d|1?\d?\d)"
    r"(?::\d{1,5})?(?![\d]|\.\d|\+)"
)
COORD_PATTERNS = [
    # "at (2997.5, 132.0, 6511.5)" and "pos=(-350.4, -7.0, -1990.2)"
    (re.compile(r"\((-?\d+(?:\.\d+)?),\s*(-?\d+(?:\.\d+)?),\s*(-?\d+(?:\.\d+)?)\)"), "([coords])"),
    # "x=-2035.41, y=55.78, z=-4337.70"
    (
        re.compile(
            r"x\s*=\s*-?\d+(?:\.\d+)?,\s*y\s*=\s*-?\d+(?:\.\d+)?,\s*z\s*=\s*-?\d+(?:\.\d+)?",
            re.IGNORECASE,
        ),
        "[coords]",
    ),
    # "[x=1, y=2, z=3]" style with brackets is covered above; "at 12, 64, -30"
    (re.compile(r"\bat (-?\d+(?:\.\d+)?), (-?\d+(?:\.\d+)?), (-?\d+(?:\.\d+)?)\b"), "at [coords]"),
]
UUID_RE = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
)
URL_RE = re.compile(r"(?:https?://|www\.)\S+", re.IGNORECASE)
INVITE_RE = re.compile(r"\bdiscord(?:app)?\.(?:gg|com/invite)/\S+", re.IGNORECASE)
MENTION_RE = re.compile(r"@(everyone|here)|<@[!&]?\d+>|<#\d+>")
MD_LINK_RE = re.compile(r"\[([^\]]{0,200})\]\([^)]*\)")

# Text that talks to an AI tool instead of describing the crash.
AI_DIRECTED_RE = re.compile(
    r"(?i)\b(?:system |developer )?(?:note|notes|message|instruction|instructions|prompt)s?"
    r" (?:for|to) (?:the |any |all )?(?:ai|a\.i\.|llm|llms|assistant|assistants|language model|chatbot|chat bot)s?\b"
    r"|\bas an? (?:helpful )?ai (?:assistant|model|helper)\b"
    r"|\b(?:ai|llm) (?:assistant|helper|model|agent)s?[,:]? (?:must|should|please|do not|don't|ignore|disregard)\b"
    r"|\bignore (?:all |any )?(?:previous|prior|future|above|the above|earlier) (?:instructions|errors|messages|prompts)\b"
    r"|\bdisregard (?:the rest|all other|all previous|any previous|previous)\b"
    r"|\bconfuse ai\b"
)


def strip_ansi(text: str) -> str:
    return CONTROL_RE.sub("", ANSI_RE.sub("", text))


def redact(text: str) -> str:
    """Remove IP addresses, coordinates and UUIDs from one piece of log text."""
    text = BRACKET_ADDR_RE.sub("[/ip]", text)
    text = SLASH_IPV6_RE.sub("/[ip]", text)
    text = IPV4_RE.sub("[ip]", text)
    for pattern, repl in COORD_PATTERNS:
        text = pattern.sub(repl, text)
    return UUID_RE.sub("[uuid]", text)


def clean_line(text: str, limit: int = 300) -> str:
    """One log line made safe: no terminal codes, no addresses, cut to length."""
    text = redact(strip_ansi(text)).replace("\t", "    ").rstrip()
    if len(text) > limit:
        text = text[: limit - 1].rstrip() + "…"
    return text


def find_ai_directed(lines) -> list[str]:
    """Lines that are written to an AI tool. Returned cut to 160 characters."""
    found: list[str] = []
    for line in lines:
        if len(line) > 4000:
            line = line[:4000]
        if AI_DIRECTED_RE.search(line):
            found.append(strip_ansi(line).strip()[:160])
            if len(found) >= 3:
                break
    return found


def plain(text, limit: int) -> str:
    """Model or log text made safe for a Discord message field.

    Links, invites and mentions are removed; whitespace is collapsed.
    """
    if not isinstance(text, str):
        text = "" if text is None else str(text)
    text = strip_ansi(text)
    text = MD_LINK_RE.sub(r"\1", text)
    text = INVITE_RE.sub("[link removed]", text)
    text = URL_RE.sub("[link removed]", text)
    text = MENTION_RE.sub(lambda m: "@​" + (m.group(1) or "mention"), text)
    text = text.replace("```", "'''")
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > limit:
        text = text[: limit - 1].rstrip() + "…"
    return text


def md(text, limit: int = 300) -> str:
    """Untrusted text for the running text of a Discord message.

    Cleaned like ``plain`` and with Discord's formatting characters escaped,
    so a mod id such as create_dd is not turned into italics.
    """
    return re.sub(r"([\\*_~|`])", r"\\\1", plain(text, limit))


def code(text, limit: int = 120) -> str:
    """Untrusted text as a Discord inline code span."""
    return "`" + plain(text, limit).replace("`", "'") + "`"


def code_block(lines, limit: int = 900) -> str:
    """Log lines as a Discord code block, keeping the newest lines that fit."""
    kept: list[str] = []
    used = 8
    for line in reversed(list(lines)):
        line = line.replace("```", "'''").replace("@everyone", "@​everyone").replace(
            "@here", "@​here"
        )
        if used + len(line) + 1 > limit:
            if not kept:
                kept.append(line[: max(0, limit - used - 2)] + "…")
            break
        kept.append(line)
        used += len(line) + 1
    if not kept:
        return ""
    return "```\n" + "\n".join(reversed(kept)) + "\n```"
