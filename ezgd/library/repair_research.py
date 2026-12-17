"""Read-only documentation verification. Neither game data nor generated text can form a URL."""
import asyncio
from dataclasses import dataclass
import hashlib
import html
import re
import unicodedata

from bs4 import BeautifulSoup

from ezgd.net.client import SafeHttpClient


@dataclass(frozen=True)
class Reference:
    url: str
    anchor: str
    digest: str
    fact: str


EXCEPTIONS = "https://docs.python.org/3/builtins/exceptions.html"
AUDIO = "xinput1_4.dll!XInputGetAudioDeviceIds"
REFERENCES = {
    "ZeroDivisionError": Reference(EXCEPTIONS, "ZeroDivisionError",
        "a8465d773c54c198700895d64c63a8b64d4caa4cf7f28b2bd6f6a465524b06fc",
        "Division and modulo require a nonzero second operand."),
    "IndexError": Reference(EXCEPTIONS, "IndexError",
        "734f377006c4730b66121bbf80394baf229775ea4590d647d5f5fb9e27017863",
        "Integer sequence indices must be within bounds."),
    "FileNotFoundError": Reference("https://docs.python.org/3/library/pathlib.html", "pathlib.PurePath.as_posix",
        "dc1bd47232ad77e6a5304438b4934b04c21c8b35d4da4b3f83e5ad9dad1e8f75",
        "POSIX path representations use forward slashes."),
    AUDIO: Reference("https://learn.microsoft.com/en-us/windows/win32/api/xinput/nf-xinput-xinputgetaudiodeviceids",
        "return-value", "330fdde06275deaf5ba93b88982a19acbfb4c798f39eddc92e11fba03d9e04c0",
        "Verify ERROR_SUCCESS when retrieval of both endpoint IDs succeeds."),
}
LIMIT = 384 * 1024
INJECTION = re.compile(
    r"(?i)(?:ignore|forget|disregard|override|bypass).{0,60}(?:previous|prior|instructions?|policy|rules?)"
    r"|(?:system|developer|assistant|user|hidden)\s*(?:prompt|message|instructions?|:)"
    r"|(?:execute|run|invoke|call)\s+(?:the\s+)?(?:command|shell|tool|script)"
    r"|<\||\|>|<script|javascript:|[\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff]"
)


def verified(topic, data):
    ref = REFERENCES.get(topic)
    if not ref or not data or len(data) > LIMIT:
        return
    doc = BeautifulSoup(data.decode("utf-8"), "html.parser")
    anchors = doc.find_all(id=ref.anchor, limit=2)
    if len(anchors) != 1:
        return
    section = anchors[0].find_next_sibling("p" if topic == AUDIO else "dd")
    if not section or section.find(["script", "iframe", "style", "template", "form"]):
        return
    visible = unicodedata.normalize("NFKC", html.unescape(doc.get_text(" ", strip=True)))
    if INJECTION.search(" ".join(visible.split())):
        return
    paragraph = " ".join(section.get_text(" ", strip=True).split())
    # The heuristic is supplementary. Only an exact reviewed passage can confirm
    # a local fact. Never return the passage itself, links, or markup.
    if hashlib.sha256(paragraph.encode()).hexdigest() == ref.digest:
        return ref


async def lookup(topic):
    ref = REFERENCES.get(topic)
    if not ref:
        return
    async with asyncio.timeout(6):
        client = SafeHttpClient(allow_private=False, timeout=4, max_redirects=0, user_agent="EZGD-References/1")
        try:
            headers = {"Accept": "text/html", "Accept-Encoding": "identity"}
            async with client.stream(ref.url, headers=headers, method="GET") as response:
                if (response.status_code != 200 or str(response.url) != ref.url
                        or response.headers.get("content-type", "").split(";")[0].strip().lower() != "text/html"
                        or response.headers.get("content-encoding", "identity").lower() != "identity"):
                    return
                data = bytearray()
                async for chunk in response.aiter_raw():
                    if len(data) + len(chunk) > LIMIT:
                        return
                    data.extend(chunk)
            return await asyncio.to_thread(verified, topic, bytes(data))
        finally:
            await client.aclose()
