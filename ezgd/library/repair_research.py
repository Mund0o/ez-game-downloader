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
WIN_ERRORS = "https://learn.microsoft.com/en-us/windows/win32/debug/system-error-codes--0-499-"
SEARCH_ORDER = "https://learn.microsoft.com/en-us/windows/win32/dlls/dynamic-link-library-search-order"
REFERENCES = {
    "loader-126": Reference(WIN_ERRORS, "ERROR_MOD_NOT_FOUND",
        "0402554ff16d91692e8cd6029a5bea8fac9fa6a1caf235f27f41079546fbe917",
        "Check the module and the libraries it needs."),
    "loader-127": Reference(WIN_ERRORS, "ERROR_PROC_NOT_FOUND",
        "3a544920a9817b539e3457ef04726c8559308f5137a588d022f66b94064c36fe",
        "Check for an unavailable exported function."),
    "loader-193": Reference(WIN_ERRORS, "ERROR_BAD_EXE_FORMAT",
        "f71a80d6dddc510cb763778dfa88f3cd58f54742d744d5b303af0e542cac03d3",
        "Compare the executable format and library architecture."),
    "dependency-search": Reference(SEARCH_ORDER, "factors-that-affect-searching",
        "e3badb055c2ebaba4c55c5e2d27fbb0ac398480a6ad88fadd18031077741457b",
        "Trace dependent libraries separately even when the first library was found by path."),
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
    anchor = anchors[0]
    if ref.url == WIN_ERRORS:
        if anchor.parent.name != "p":
            return
        sections = anchor.parent.find_next_siblings("p", limit=2)
    elif ref.url == SEARCH_ORDER:
        sections = [p for p in anchor.find_next_siblings("p", limit=10)
                    if p.find_previous(["h2", "h3"]) == anchor and p.text.startswith("If a DLL has dependencies")]
    else:
        sections = [anchor.find_next_sibling("p" if topic == AUDIO else "dd")]
    if not sections or any(not p or p.find(["script", "iframe", "style", "template", "form"]) for p in sections):
        return
    visible = unicodedata.normalize("NFKC", html.unescape(doc.get_text(" ", strip=True)))
    if INJECTION.search(" ".join(visible.split())):
        return
    paragraph = " ".join(" ".join(p.get_text(" ", strip=True) for p in sections).split())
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
