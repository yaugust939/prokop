"""Очистка HTML в текст и декодирование байтов ответа (stdlib).

- ``decode_bytes``: charset из заголовка ``Content-Type`` → meta-sniff →
  utf-8; декодирование с ``errors="replace"``.
- ``extract_text``: удаление ``script/style/noscript/nav/header/footer/
  aside/form/svg/template/iframe``, блочные теги → перевод строки,
  схлопывание пробелов, декодирование сущностей, извлечение ``<title>``,
  обрезка до ``max_chars`` с флагом ``truncated``.
"""

from __future__ import annotations

import codecs
import re
from dataclasses import dataclass
from html.parser import HTMLParser

#: Теги, содержимое которых не попадает в текст.
SKIP_TAGS = frozenset(
    {
        "script",
        "style",
        "noscript",
        "nav",
        "header",
        "footer",
        "aside",
        "form",
        "svg",
        "template",
        "iframe",
    }
)

#: Блочные теги: дают перевод строки до/после содержимого.
BLOCK_TAGS = frozenset(
    {
        "address",
        "article",
        "blockquote",
        "br",
        "dd",
        "div",
        "dl",
        "dt",
        "figcaption",
        "figure",
        "footer",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "header",
        "hr",
        "li",
        "main",
        "nav",
        "ol",
        "p",
        "pre",
        "section",
        "table",
        "tbody",
        "td",
        "tfoot",
        "th",
        "thead",
        "tr",
        "ul",
    }
)

_HEADER_CHARSET_RE = re.compile(r"charset\s*=\s*[\"']?([^;\"'\s]+)", re.IGNORECASE)
_META_CHARSET_RE = re.compile(
    r"<meta[^>]+charset\s*=\s*[\"']?\s*([A-Za-z0-9_.\-]+)", re.IGNORECASE
)
_META_CONTENT_CHARSET_RE = re.compile(
    r"<meta[^>]+content\s*=\s*[\"'][^\"']*charset\s*=\s*([A-Za-z0-9_.\-]+)",
    re.IGNORECASE,
)
_XML_ENCODING_RE = re.compile(
    r"<\?xml[^>]+encoding\s*=\s*[\"']([A-Za-z0-9_.\-]+)", re.IGNORECASE
)
_META_SNIFF_BYTES = 4096


@dataclass(frozen=True)
class ExtractedText:
    """Результат очистки HTML: заголовок, текст, признак обрезки."""

    title: str
    text: str
    truncated: bool


def _valid_codec(name: str | None) -> str | None:
    if not name:
        return None
    candidate = name.strip().strip("\"'").lower()
    if not candidate:
        return None
    try:
        codecs.lookup(candidate)
    except LookupError:
        return None
    return candidate


def _charset_from_header(content_type: str | None) -> str | None:
    if not content_type:
        return None
    match = _HEADER_CHARSET_RE.search(content_type)
    if not match:
        return None
    return _valid_codec(match.group(1))


def _charset_from_meta(data: bytes) -> str | None:
    head = data[:_META_SNIFF_BYTES].decode("latin-1", errors="ignore")
    for regex in (_META_CHARSET_RE, _META_CONTENT_CHARSET_RE, _XML_ENCODING_RE):
        match = regex.search(head)
        if match:
            codec = _valid_codec(match.group(1))
            if codec:
                return codec
    return None


def decode_bytes(data: bytes, content_type: str | None = None) -> str:
    """Декодировать байты ответа: заголовок → meta-sniff → utf-8."""
    if isinstance(data, bytearray):
        data = bytes(data)
    if not isinstance(data, (bytes, str)):
        data = bytes(data)
    charset = _charset_from_header(content_type)
    if charset is None and isinstance(data, bytes):
        charset = _charset_from_meta(data)
    if charset is None:
        charset = "utf-8"
    encoding = charset
    if encoding in ("utf-8", "utf8") and isinstance(data, bytes) and data.startswith(
        codecs.BOM_UTF8
    ):
        encoding = "utf-8-sig"
    try:
        text = data.decode(encoding, errors="replace")
    except (LookupError, TypeError):
        text = data.decode("utf-8", errors="replace")
    return text.lstrip("\ufeff")


def normalize_text(text: str) -> str:
    """Схлопнуть пробелы: одна строка на блок, пустые строки убрать."""
    if not text:
        return ""
    cleaned = text.replace("\xa0", " ").replace("\r\n", "\n").replace("\r", "\n")
    lines: list[str] = []
    for raw in cleaned.split("\n"):
        line = re.sub(r"[ \t\f\v]+", " ", raw).strip()
        if line:
            lines.append(line)
    return "\n".join(lines)


class _TextExtractor(HTMLParser):
    """HTMLParser, собирающий видимый текст и ``<title>``."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._parts: list[str] = []
        self._title_parts: list[str] = []
        self._in_title = False
        self._title_seen = False

    def handle_starttag(self, tag: str, attrs) -> None:
        name = tag.lower()
        if name == "title" and not self._in_title and self._skip_depth == 0:
            if not self._title_seen:
                self._in_title = True
                self._title_seen = True
            return
        if name in SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth:
            return
        if name in BLOCK_TAGS:
            self._parts.append("\n")

    def handle_startendtag(self, tag: str, attrs) -> None:
        name = tag.lower()
        if name in SKIP_TAGS or self._skip_depth:
            return
        if name in BLOCK_TAGS:
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        name = tag.lower()
        if name == "title" and self._in_title:
            self._in_title = False
            return
        if name in SKIP_TAGS:
            if self._skip_depth > 0:
                self._skip_depth -= 1
            return
        if self._skip_depth:
            return
        if name in BLOCK_TAGS:
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self._title_parts.append(data)
            return
        if self._skip_depth:
            return
        self._parts.append(data)

    @property
    def title(self) -> str:
        return re.sub(r"\s+", " ", "".join(self._title_parts)).strip()

    @property
    def text(self) -> str:
        return normalize_text("".join(self._parts))


def extract_text(html_text: str, max_chars: int = 4000) -> ExtractedText:
    """Извлечь заголовок и очищенный текст из HTML, обрезать до ``max_chars``."""
    if not isinstance(html_text, str):
        html_text = str(html_text or "")
    if max_chars is None:
        max_chars = 4000
    try:
        limit = int(max_chars)
    except (TypeError, ValueError):
        limit = 4000
    if limit < 0:
        limit = 0
    parser = _TextExtractor()
    try:
        parser.feed(html_text)
        parser.close()
    except Exception:
        # Битый HTML: отдаём то, что успели собрать.
        pass
    text = parser.text
    truncated = False
    if len(text) > limit:
        text = text[:limit]
        truncated = True
    return ExtractedText(title=parser.title, text=text, truncated=truncated)
