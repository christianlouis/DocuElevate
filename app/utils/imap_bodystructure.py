"""Conservative BODYSTRUCTURE classification for bounded IMAP scans."""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from email.header import decode_header, make_header
from email.message import Message
from email.utils import collapse_rfc2231_value

_MAX_BYTES = 64 * 1024
_MAX_DEPTH = 32
_MAX_TOKENS = 20_000
_METADATA_PREFIX = re.compile(rb"^\s*(?:\*\s+)?\d+\s+(?:FETCH\s+)?\(\s*UID\s+(\d+)\s+BODYSTRUCTURE\s+", re.IGNORECASE)


class _ParseError(ValueError):
    pass


def _tokens(value: str) -> Iterator[object]:
    index = 0
    token_count = 0
    while index < len(value):
        token_count += 1
        if token_count > _MAX_TOKENS:
            raise _ParseError("too many tokens")
        if value[index].isspace():
            index += 1
        elif value[index] in "()":
            yield value[index]
            index += 1
        elif value[index] == '"':
            index += 1
            chars: list[str] = []
            while index < len(value):
                char = value[index]
                index += 1
                if char == "\\":
                    if index >= len(value):
                        raise _ParseError("unterminated escape")
                    chars.append(value[index])
                    index += 1
                elif char == '"':
                    yield ("string", "".join(chars))
                    break
                else:
                    chars.append(char)
            else:
                raise _ParseError("unterminated string")
        elif value[index] == "{":
            raise _ParseError("literal bodystructure unsupported")
        else:
            end = index
            while end < len(value) and not value[end].isspace() and value[end] not in "()":
                end += 1
            yield ("atom", value[index:end])
            index = end


def _parse(tokens: Iterator[object]) -> list[object]:
    if next(tokens, None) != "(":
        raise _ParseError("structure must start with list")

    def parse_list(depth: int = 1) -> list[object]:
        if depth > _MAX_DEPTH:
            raise _ParseError("structure too deep")
        result: list[object] = []
        for token in tokens:
            if token == ")":
                return result
            if token == "(":
                result.append(parse_list(depth + 1))
            else:
                result.append(token)
        raise _ParseError("unbalanced list")

    result = parse_list()
    if next(tokens, None) is not None:
        raise _ParseError("trailing structure data")
    return result


def _text_value(value: object) -> str | None:
    if isinstance(value, tuple) and len(value) == 2 and value[0] == "string" and isinstance(value[1], str):
        return value[1]
    return None


def _atom_value(value: object) -> str | None:
    if isinstance(value, tuple) and len(value) == 2 and value[0] == "atom" and isinstance(value[1], str):
        return value[1]
    return None


def _nil(value: object) -> bool:
    atom = _atom_value(value)
    return atom is not None and atom.upper() == "NIL"


def _integer(value: object) -> bool:
    atom = _atom_value(value)
    return atom is not None and atom.isdigit()


def _safe_parameters(value: object) -> bool:
    """Accept only complete, nameless content-type parameter lists."""
    if _nil(value):
        return True
    if not isinstance(value, list) or len(value) % 2:
        return False
    for key, item in zip(value[::2], value[1::2], strict=False):
        key_text = _text_value(key)
        item_text = _text_value(item)
        if key_text is None or item_text is None:
            return False
        if re.search(r"(?:^|[-_])(name|filename)(?:\*\d*\*?|$)", key_text, re.IGNORECASE):
            return False
    return True


def _text_only(node: object) -> bool:
    """Prove a single complete body is plain/html text without extensions."""
    if not isinstance(node, list) or len(node) < 8:
        return False
    media_type = _text_value(node[0])
    subtype = _text_value(node[1])
    if media_type is None or subtype is None:
        return False
    if media_type.lower() != "text" or subtype.lower() not in {"plain", "html"}:
        return False
    if not _safe_parameters(node[2]) or not _nil(node[3]) or not _nil(node[4]):
        return False
    encoding = _text_value(node[5])
    if encoding is None or encoding.lower() not in {"7bit", "8bit", "binary", "base64", "quoted-printable"}:
        return False
    if not _integer(node[6]) or not _integer(node[7]):
        return False
    # BODY extensions have position-specific grammar.  Treat every non-NIL
    # extension (including disposition/language/location) as unknown.
    return all(_nil(value) for value in node[8:])


def bodystructure_proves_no_named_attachment(value: bytes | str) -> bool:
    """Return true only for a bounded, complete, nameless text body."""
    try:
        if isinstance(value, bytes):
            if len(value) > _MAX_BYTES:
                return False
            text = value.decode("ascii")
        else:
            if len(value.encode("ascii")) > _MAX_BYTES:
                return False
            text = value
        return _text_only(_parse(_tokens(text)))
    except (UnicodeDecodeError, UnicodeEncodeError, _ParseError):
        return False


def metadata_uid_and_structure(item: object) -> tuple[int | None, bytes | None]:
    """Extract a bounded ``UID BODYSTRUCTURE`` raw FETCH response only.

    imaplib can return tuples for literal payloads. Those have different
    framing and are deliberately not interpreted as metadata.
    """
    if not isinstance(item, bytes) or len(item) > _MAX_BYTES:
        return None, None
    match = _METADATA_PREFIX.match(item)
    if match is None:
        return None, None
    uid = int(match.group(1))
    if uid <= 0 or match.end() >= len(item) or item[match.end()] != ord("("):
        return None, None
    start = match.end()
    depth = 0
    quoted = False
    escaped = False
    for index in range(start, len(item)):
        char = item[index]
        if quoted and escaped:
            escaped = False
        elif quoted and char == ord("\\"):
            escaped = True
        elif char == ord('"'):
            quoted = not quoted
        elif not quoted and char == ord("("):
            depth += 1
        elif not quoted and char == ord(")"):
            depth -= 1
            if depth == 0:
                if item[index + 1 :].strip() != b")":
                    return None, None
                return uid, item[start : index + 1]
    return None, None


@dataclass(frozen=True)
class AttachmentPart:
    """One named part of a mail, as the server describes it without sending its content."""

    section: str
    filename: str
    mime_type: str
    size: int
    embedded: bool
    encoding: str


def joined_metadata(data: Iterable[object]) -> list[bytes]:
    """Put FETCH responses back together: ``imaplib`` splits them where the server sent a literal.

    Literals become quoted strings, so the parser above can read them.
    """
    result: list[bytes] = []
    pending = b""
    for item in data:
        if isinstance(item, tuple) and len(item) > 1 and isinstance(item[0], bytes) and isinstance(item[1], bytes):
            quoted = item[1].replace(b"\\", b"\\\\").replace(b'"', b'\\"')
            pending += re.sub(rb"\{\d+\}$", b"", item[0]) + b'"' + quoted + b'"'
        elif isinstance(item, bytes):
            result.append(pending + item)
            pending = b""
    return result


def _parameters(value: object) -> dict[str, str]:
    if not isinstance(value, list):
        return {}
    pairs = zip(value[::2], value[1::2], strict=False)
    return {(_text_value(k) or "").lower(): _text_value(v) or "" for k, v in pairs if _text_value(k)}


def _named(parameters: dict[str, str], key: str) -> str | None:
    """Return the decoded *key* parameter, including the split and encoded forms of RFC 2231 and RFC 2047."""
    header = "attachment"
    for name, value in parameters.items():
        if name.split("*", 1)[0] == key:
            escaped = value.replace("\\", "\\\\").replace('"', '\\"')
            header += f"; {name}={value}" if name.endswith("*") else f'; {name}="{escaped}"'
    message = Message()
    message["Content-Disposition"] = header
    raw = message.get_param(key, header="content-disposition")
    if raw is None:
        return None
    text = collapse_rfc2231_value(raw)  # type: ignore[arg-type]
    try:
        return str(make_header(decode_header(text)))
    except (LookupError, UnicodeDecodeError, ValueError):
        return text


def _leaf(node: list[object], section: str) -> AttachmentPart | None:
    kind = f"{_text_value(node[0]) or ''}/{_text_value(node[1]) or ''}".lower()
    # The fields before the disposition differ: text has a line count, a mail has envelope, body and line count.
    position = 9 if kind.startswith("text/") else 11 if kind == "message/rfc822" else 8
    disposition = node[position] if len(node) > position else None
    name = None
    if isinstance(disposition, list) and len(disposition) > 1:
        name = _named(_parameters(disposition[1]), "filename")
    name = name or _named(_parameters(node[2]), "name")
    if not name:
        return None
    encoding = (_text_value(node[5]) or "").lower()
    size = int(_atom_value(node[6]) or 0) if _integer(node[6]) else 0
    return AttachmentPart(
        section=section,
        filename=name,
        mime_type=kind,
        size=size * 3 // 4 if encoding == "base64" else size,
        embedded=not _nil(node[3]),
        encoding=encoding,
    )


def _collect_parts(node: object, prefix: str, own: str) -> list[AttachmentPart]:
    """Walk one body. *prefix* leads its children, *own* is its section when it is not a multipart."""
    if not isinstance(node, list) or not node:
        raise _ParseError("empty body")
    if isinstance(node[0], list):
        found: list[AttachmentPart] = []
        children = [child for child in node if isinstance(child, list)]
        # The children come first; lists after the subtype are parameters.
        subtype = next(index for index, child in enumerate(node) if not isinstance(child, list))
        for number, child in enumerate(children[:subtype], start=1):
            section = f"{prefix}{number}"
            found += _collect_parts(child, f"{section}.", section)
        return found
    if len(node) < 7:
        raise _ParseError("incomplete part")
    leaf = _leaf(node, own)
    found = [leaf] if leaf else []
    if (_text_value(node[0]) or "").lower() == "message" and len(node) > 8 and isinstance(node[8], list):
        found += _collect_parts(node[8], f"{own}.", f"{own}.1")
    return found


def attachment_parts(structure: bytes) -> list[AttachmentPart] | None:
    """Return the named parts of a mail from its ``BODYSTRUCTURE``, or ``None`` when it cannot be read."""
    if len(structure) > _MAX_BYTES:
        return None
    try:
        return _collect_parts(_parse(_tokens(structure.decode("utf-8", errors="replace"))), "", "1")
    except (_ParseError, StopIteration):
        return None
