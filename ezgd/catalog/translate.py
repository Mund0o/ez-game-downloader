"""Russian to English by MyMemory's public translation service (no account, no key; a few thousand letters a day).
Only for texts that exist nowhere in English. It is sent the text and nothing else."""

from __future__ import annotations

import html
import json
import re
from urllib.parse import quote

URL = "https://api.mymemory.translated.net/get?q={text}&langpair=ru%7Cen"
PIECE = 450                          # letters: the service takes 500 at a time


class NotNow(RuntimeError):
    """The day's share is used up, or the service has trouble."""


def pieces(text: str) -> list[str]:
    """Whole sentences together, as many as fit."""
    out: list[str] = []
    for s in re.split(r"(?<=[.!?…])\s+", " ".join(text.split())):
        while len(s) > PIECE:                                      # one endless sentence
            cut = s.rfind(" ", 0, PIECE)
            cut = cut if cut > 0 else PIECE
            out.append(s[:cut])
            s = s[cut:].strip()
        if out and len(out[-1]) + 1 + len(s) <= PIECE:
            out[-1] += " " + s
        elif s:
            out.append(s)
    return out


async def to_english(client, text: str) -> str:
    done = []
    for p in pieces(text):
        res = await client.fetch(URL.format(text=quote(p)), max_bytes=512 * 1024, headers={"Accept": "application/json"})
        try:
            d = json.loads(res.content)
            said = d["responseData"]["translatedText"]
        except (ValueError, KeyError, TypeError) as exc:
            raise NotNow(f"the translator answered HTTP {res.status}") from exc
        if res.status != 200 or str(d.get("responseStatus")) != "200" or d.get("quotaFinished") or not said:
            raise NotNow(f"the translator said no ({d.get('responseStatus')})")
        done.append(html.unescape(said).strip())
    return " ".join(done)
