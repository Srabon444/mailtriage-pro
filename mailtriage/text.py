import re
from email.message import EmailMessage
from html.parser import HTMLParser

MAX_CHARS = 20_000
BANGLA_DIGITS = str.maketrans("০১২৩৪৫৬৭৮৯０１２３４５６７８９", "01234567890123456789")
SKIP_TAGS = {"script", "style", "head", "title", "template", "noscript"}
VOID_TAGS = {"br", "hr", "img", "input", "meta", "link", "area", "base", "col", "embed", "source", "track", "wbr"}
BLOCK_TAGS = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "table", "ul", "ol", "blockquote"}
HIDDEN_STYLE = re.compile(
    r"display\s*:\s*none|visibility\s*:\s*hidden|font-size\s*:\s*0(?![.\d])|opacity\s*:\s*0(?![.\d])", re.I
)

REPLY_MARKERS = re.compile(
    r"^(on .{0,200} wrote:|-{2,} ?original message ?-{2,}|from: .+@.+|sent from my \w+)\s*$", re.I | re.M
)
LONG_NUMBER = re.compile(r"(?<![0-9])[0-9](?:[ ./-]?[0-9]){9,}(?![0-9])", re.ASCII)
SECRET = re.compile(
    r"\b(otp|pin|cvv|cvc|password|passcode|code)\b((?:\s+(?:number|no|code))?\W{0,3}(?:is|was|:)?\W{0,3})"
    r"([0-9](?:[ -]?[0-9]){2,7})(?![0-9])",
    re.I | re.ASCII,
)


class _HtmlText(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.hidden_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in VOID_TAGS:
            if tag == "br" and not self.hidden_depth:
                self.parts.append("\n")
            return
        values = dict(attrs)
        hidden = tag in SKIP_TAGS or "hidden" in values or HIDDEN_STYLE.search(values.get("style") or "")
        if self.hidden_depth or hidden:
            self.hidden_depth += 1
        elif tag in BLOCK_TAGS:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in VOID_TAGS:
            return
        if self.hidden_depth:
            self.hidden_depth -= 1
        elif tag in BLOCK_TAGS:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self.hidden_depth:
            self.parts.append(data)


def html_to_text(html: str) -> str:
    parser = _HtmlText()
    parser.feed(html[: MAX_CHARS * 5])
    parser.close()
    return "".join(parser.parts)


def body_text(msg: EmailMessage) -> str:
    part = msg.get_body(preferencelist=("plain", "html"))
    if part is None:
        return ""
    try:
        content = part.get_content()
    except (LookupError, UnicodeError, AssertionError):
        content = (part.get_payload(decode=True) or b"").decode("utf-8", "replace")
    if not isinstance(content, str):
        return ""
    if part.get_content_type() == "text/html":
        content = html_to_text(content)
    return content


def strip_reply(text: str) -> str:
    marker = REPLY_MARKERS.search(text)
    if marker:
        text = text[: marker.start()]
    lines = []
    for line in text.splitlines():
        if line.rstrip() == "--":
            break
        if not line.lstrip().startswith(">"):
            lines.append(line.rstrip())
    return "\n".join(lines)


def clean(text: str) -> str:
    text = text.translate(BANGLA_DIGITS).replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[ \t ]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()[:MAX_CHARS]


def _mask_number(match: re.Match) -> str:
    digits = re.sub(r"[^0-9]", "", match.group(0))
    return f"**** {digits[-4:]}"


def mask(text: str) -> str:
    text = text.translate(BANGLA_DIGITS)
    text = LONG_NUMBER.sub(_mask_number, text)
    return SECRET.sub(lambda m: f"{m.group(1)}{m.group(2)}***", text)


def one_line(text: str, limit: int = 200) -> str:
    return re.sub(r"\s+", " ", text).strip()[:limit]


def first_paragraph(text: str, limit: int = 500) -> str:
    for block in re.split(r"\n\s*\n", text):
        stripped = block.strip()
        if stripped and not re.match(r"^(dear|hi|hello|hey)\b[^\n]{0,40}$", stripped, re.I):
            return one_line(stripped, limit)
    return one_line(text, limit)
