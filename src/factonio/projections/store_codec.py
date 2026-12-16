"""Pure codec of one persisted projection entry (`store`): exact typed strict-JSON encode / decode, no I/O.

An entry is one JSON object ``{"format", "code", "python", "schemas", "stores", "home", "sha256", "entry"}``: the
`Header` the
running process expects, the SHA-256 of the raw ``entry`` bytes and ``entry`` itself, ``[[key, version, grain],
mode, payload]``. JSON has no tuple or frozenset, so those values are tagged: an array is a ``list``, ``{"t": [...]}`` a
``tuple``, ``{"s": [...]}`` a ``frozenset`` and ``{"d": [[key, value], ...]}`` a ``dict`` (str keys, insertion order
kept). The key / version / grain triple is always tagged. A payload of only ``dict`` (str keys), ``list`` and scalars
is plain JSON (mode ``0``), a ``tuple`` of such items a plain array (mode ``2``, every ``(detail, attention)`` view),
any other payload tagged (mode ``1``). Only ``None``, ``bool``, ``int``, finite ``float`` and ``str`` are scalars;
anything else (subclasses included), a string holding a surrogate code point (JSON escapes it like half of a UTF-16
pair, so it cannot round-trip) and an integer too long to convert are refused on encode. Every entry is written
ASCII-escaped.

Decoding accepts only an entry of the expected `Header` whose hash matches, and parses it strictly: any other format
number, source digest, Python, schema cookie or home, a changed byte, a truncation, non-ASCII bytes, a duplicate
object key or set member, an unknown or malformed tag, trailing data, ``NaN`` / ``Infinity`` or oversized input raises
`EntryError`.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from json.encoder import encode_basestring_ascii
from typing import Any, Callable, Hashable, NamedTuple, Optional

from ..foundation.validators import no_duplicate_keys

FORMAT = 1
MAX_ENTRY_BYTES = 8 * 1024 * 1024
_SHA_LEN = 64
_ENTRY_SEP = b'","entry":'
_PLAIN, _TAGGED, _PAIR = 0, 1, 2
_ESCAPE = encode_basestring_ascii  # the escaping `json.dumps(ensure_ascii=True)` applies to every string
_SURROGATE = re.compile("[\ud800-\udfff]")  # escaped like a UTF-16 pair half: a string with one cannot round-trip


class EntryError(ValueError):
    """An entry that must not be used (foreign, stale, damaged or unencodable)."""


class Header(NamedTuple):
    """What an entry is valid for: the format, source digest, Python ``major.minor``, the `kanban.db` / `trail.db`
    schema cookies and file identities (every stored version already binds them: an entry of a recreated store can
    never hit, so it is refused before decoding) and the resolved root Hermes home of the process that may use it."""

    code: str
    python: str
    schemas: tuple[Optional[int], Optional[int]]
    stores: tuple[str, str]
    home: str


class Entry(NamedTuple):
    key: Hashable
    version: Hashable
    grain: Any
    payload: Any


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=True, separators=(",", ":"), allow_nan=False)


_SCALARS = frozenset({int, bool})


def _round_trips(value: str) -> bool:
    return value.isascii() or not _SURROGATE.search(value)


def _text(value: str) -> str:
    if not _round_trips(value):
        raise EntryError("a string holding a surrogate code point cannot round-trip")
    return value


def _finite_float(value: Any) -> bool:
    if type(value) is not float:
        return False
    if not math.isfinite(value):
        raise EntryError("non-finite float")
    return True


def _seq(head: str, values: Any, out: list[str]) -> None:
    out.append(head)
    for i, value in enumerate(values):
        if i:
            out.append(",")
        _emit(value, out)
    out.append("]" if head == "[" else "]}")


def _emit_dict(value: dict[Any, Any], out: list[str]) -> None:
    out.append('{"d":[')
    for i, (key, item) in enumerate(value.items()):
        if type(key) is not str:
            raise EntryError("non-string mapping key")
        out.append(",[" if i else "[")
        out.append(_ESCAPE(_text(key)))
        out.append(",")
        _emit(item, out)
        out.append("]")
    out.append("]}")


def _emit_float(value: float, out: list[str]) -> None:
    _finite_float(value)
    out.append(float.__repr__(value))


def _ordered(members: frozenset[Any]) -> list[Any]:
    """Set members in a deterministic order (natural when comparable, else by their encoding)."""
    try:
        return sorted(members)
    except TypeError:
        return sorted(members, key=lambda v: "".join(_emit(v, []) or []))


_EMIT: dict[type, Any] = {
    str: lambda v, out: out.append(_ESCAPE(_text(v))), bool: lambda v, out: out.append("true" if v else "false"),
    int: lambda v, out: out.append(int.__repr__(v)), type(None): lambda v, out: out.append("null"),
    float: _emit_float, list: lambda v, out: _seq("[", v, out), tuple: lambda v, out: _seq('{"t":[', v, out),
    frozenset: lambda v, out: _seq('{"s":[', _ordered(v), out), dict: _emit_dict,
}


def _emit(value: Any, out: list[str]) -> list[str]:
    """Append the canonical tagged JSON text of ``value`` to ``out`` (exact types only: a subclass is refused)."""
    emit = _EMIT.get(type(value))
    if emit is None:
        raise EntryError(f"unsupported type {type(value).__name__}")
    emit(value, out)
    return out


def _plain_item(value: Any) -> bool:
    kind = type(value)
    if kind in _SCALARS or value is None:
        return True
    if kind is str:
        return _round_trips(value)
    if kind is dict or kind is list:
        return _plain(value)
    return _finite_float(value)


def _plain(value: Any) -> bool:
    """``value`` holds only ``dict`` (str keys), ``list`` and scalars: plain JSON decodes it with its exact types."""
    kind = type(value)
    if kind is dict:
        for key, item in value.items():
            if type(key) is not str or not _round_trips(key) or not (item is None or _plain_item(item)):
                return False
        return True
    if kind is list:
        for item in value:
            if not (item is None or _plain_item(item)):
                return False
        return True
    return _plain_item(value)


def _finite(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise EntryError("non-finite number")
    return value


def _reject_constant(name: str) -> Any:
    raise EntryError(f"non-finite number {name}")


def _object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    try:
        return no_duplicate_keys(pairs)
    except ValueError:
        raise EntryError("duplicate object key") from None


def _members(body: list[Any]) -> frozenset[Any]:
    try:
        members = frozenset(body)
    except TypeError:
        raise EntryError("unhashable set member") from None
    if len(members) != len(body):
        raise EntryError("duplicate set member")
    return members


def _mapping(body: list[Any]) -> dict[str, Any]:
    if any(type(p) is not list or len(p) != 2 or type(p[0]) is not str for p in body):
        raise EntryError("a mapping holds [str, value] pairs")
    return _object([(k, v) for k, v in body])


_TAGS: dict[str, Callable[[list[Any]], Any]] = {"t": tuple, "s": _members, "d": _mapping}


def _tagged(pairs: list[tuple[str, Any]]) -> Any:
    """Tagged-JSON ``object_pairs_hook``: every object is exactly one known tag over an array."""
    if len(pairs) != 1 or type(pairs[0][1]) is not list or pairs[0][0] not in _TAGS:
        raise EntryError("an object must be exactly one known tag over an array")
    return _TAGS[pairs[0][0]](pairs[0][1])


_TAGGED_JSON = json.JSONDecoder(object_pairs_hook=_tagged, parse_float=_finite, parse_constant=_reject_constant)
_PLAIN_JSON = json.JSONDecoder(object_pairs_hook=_object, parse_float=_finite, parse_constant=_reject_constant)


def _parse(decoder: json.JSONDecoder, text: str, at: int = 0) -> tuple[Any, int]:
    """``(value, end)`` of the JSON document starting exactly at ``text[at]``."""
    try:
        return decoder.raw_decode(text, at)
    except EntryError:
        raise
    except (RecursionError, ValueError, TypeError) as exc:
        raise EntryError("undecodable value") from exc


def encode_value(value: Any) -> bytes:
    """Canonical tagged JSON bytes of ``value`` (`EntryError` on an unsupported type, a string that cannot round-trip
    or an integer too long to convert)."""
    try:
        return "".join(_emit(value, [])).encode("ascii")
    except EntryError:
        raise
    except (RecursionError, ValueError) as exc:
        raise EntryError("unencodable value") from exc


def decode_value(raw: bytes) -> Any:
    """Strict inverse of `encode_value` (`EntryError` on anything it would not produce a value for)."""
    try:
        text = raw.decode("ascii")
    except UnicodeDecodeError:
        raise EntryError("not ASCII JSON") from None
    value, end = _parse(_TAGGED_JSON, text)
    if end != len(text):
        raise EntryError("trailing data")
    return value


def entry_name(key: Hashable) -> str:
    """The file name of ``key``'s entry: 32 hex of the SHA-256 of its encoding, plus ``.json``."""
    return hashlib.sha256(encode_value(key)).hexdigest()[:32] + ".json"


def _prefix(header: Header) -> bytes:
    head = {"format": FORMAT, "code": header.code, "python": header.python, "schemas": list(header.schemas),
            "stores": list(header.stores), "home": header.home}
    return _canonical(head)[:-1].encode("ascii") + b',"sha256":"'


def _payload(value: Any) -> tuple[int, bytes]:
    try:
        if _plain(value):
            return _PLAIN, _canonical(value).encode("ascii")
        if type(value) is tuple and all(_plain(v) for v in value):
            return _PAIR, _canonical(list(value)).encode("ascii")
    except (RecursionError, ValueError) as exc:
        raise EntryError("unencodable value") from exc
    return _TAGGED, encode_value(value)


def encode_entry(header: Header, entry: Entry) -> bytes:
    mode, payload = _payload(entry.payload)
    body = b"[" + encode_value([entry.key, entry.version, entry.grain]) + b"," + str(mode).encode("ascii") + b"," \
        + payload + b"]"
    raw = _prefix(header) + hashlib.sha256(body).hexdigest().encode("ascii") + _ENTRY_SEP + body + b"}"
    if len(raw) > MAX_ENTRY_BYTES:
        raise EntryError("entry too large")
    return raw


def _body(header: Header, raw: bytes) -> str:
    """The ``entry`` text of ``raw`` once its header is ``header``'s and its hash matches, else `EntryError`."""
    prefix = _prefix(header)
    start = len(prefix) + _SHA_LEN + len(_ENTRY_SEP)
    if len(raw) > MAX_ENTRY_BYTES or not raw.startswith(prefix) or not raw.endswith(b"}") \
            or raw[len(prefix) + _SHA_LEN:start] != _ENTRY_SEP:
        raise EntryError("foreign or damaged header")
    body = raw[start:-1]
    if hashlib.sha256(body).hexdigest().encode("ascii") != raw[len(prefix):len(prefix) + _SHA_LEN]:
        raise EntryError("payload hash mismatch")
    try:
        return body.decode("ascii")  # every entry is written ASCII-escaped
    except UnicodeDecodeError:
        raise EntryError("not ASCII JSON") from None


def decode_entry(header: Header, raw: bytes) -> Entry:
    """The `Entry` of ``raw`` when it is exactly what `encode_entry` wrote for ``header``, else `EntryError`."""
    text = _body(header, raw)
    if not text.startswith("["):
        raise EntryError("an entry is [[key, version, grain], mode, payload]")
    meta, at = _parse(_TAGGED_JSON, text, 1)
    if type(meta) is not list or len(meta) != 3 or text[at:at + 3] not in (",0,", ",1,", ",2,"):
        raise EntryError("an entry is [[key, version, grain], mode, payload]")
    mode = int(text[at + 1])
    payload, end = _parse(_TAGGED_JSON if mode == _TAGGED else _PLAIN_JSON, text, at + 3)
    if end != len(text) - 1 or not text.endswith("]"):
        raise EntryError("trailing data")
    if mode == _PAIR:
        if type(payload) is not list:
            raise EntryError("a pair payload is an array")
        payload = tuple(payload)
    try:
        hash((meta[0], meta[1]))
    except TypeError:
        raise EntryError("unhashable key or version") from None
    return Entry(meta[0], meta[1], meta[2], payload)
