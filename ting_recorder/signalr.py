"""The parts of ASP.NET SignalR's MessagePack hub protocol the Ting data hub uses.

Handshake: the JSON `{"protocol":"messagepack","version":1}` plus 0x1E; the hub answers `{}` plus 0x1E, and hub
messages can follow in the same frame. After that every binary frame holds one or more messages, each a VarInt
length and a MessagePack array:

    Invocation  [1, headers, invocation_id, target, arguments, stream_ids]
    Completion  [3, headers, invocation_id, result_kind, result?]   kind 1 = error, 2 = void, 3 = result
    Ping        [6]
    Close       [7, error?, allow_reconnect?]

Spec: https://github.com/dotnet/aspnetcore/blob/main/src/SignalR/docs/specs/HubProtocol.md
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

import msgpack

RS = b"\x1e"
HANDSHAKE = b'{"protocol":"messagepack","version":1}' + RS

INVOCATION, COMPLETION, PING, CLOSE = 1, 3, 6, 7


class ProtocolError(Exception):
    pass


def varint(n: int) -> bytes:
    out = bytearray()
    while True:
        byte = n & 0x7F
        n >>= 7
        if n:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def frame(message: list[Any]) -> bytes:
    body = msgpack.packb(message, use_bin_type=True, datetime=True)
    return varint(len(body)) + body


def invocation(invocation_id: str, target: str, args: list[Any]) -> bytes:
    return frame([INVOCATION, {}, invocation_id, target, args, []])


def ping() -> bytes:
    return frame([PING])


def parse_handshake(data: bytes | str) -> bytes:
    """Check the hub's handshake reply; return any bytes after it."""
    raw = data.encode() if isinstance(data, str) else bytes(data)
    head, sep, rest = raw.partition(RS)
    if not sep:
        raise ProtocolError("handshake reply without a record separator")
    text = head.decode("utf-8", "replace").strip()
    if text not in ("{}", ""):
        raise ProtocolError(f"handshake refused: {text[:200]}")
    return rest


def unpack(body: bytes) -> Any:
    return msgpack.unpackb(body, raw=False, timestamp=3, strict_map_key=False)


def split(data: bytes) -> Iterator[bytes]:
    """The MessagePack bodies in one frame."""
    pos, size = 0, len(data)
    while pos < size:
        length, shift = 0, 0
        while True:
            if pos >= size:
                raise ProtocolError("truncated length")
            byte = data[pos]
            pos += 1
            length |= (byte & 0x7F) << shift
            if not byte & 0x80:
                break
            shift += 7
            if shift > 35:
                raise ProtocolError("length too long")
        if pos + length > size:
            raise ProtocolError("truncated message")
        yield data[pos:pos + length]
        pos += length


@dataclass(frozen=True)
class Message:
    kind: int
    invocation_id: str | None = None
    target: str | None = None
    args: list[Any] | None = None
    error: str | None = None


def decode(data: bytes) -> list[Message]:
    out: list[Message] = []
    for body in split(data):
        try:
            msg = unpack(body)
        except Exception as err:  # noqa: BLE001 - msgpack raises several types
            raise ProtocolError(f"undecodable message: {type(err).__name__}") from None
        if not isinstance(msg, list) or not msg or not isinstance(msg[0], int):
            raise ProtocolError("not a hub message")
        kind = msg[0]
        if kind == INVOCATION and len(msg) >= 5:
            args = msg[4] if isinstance(msg[4], list) else []
            out.append(Message(kind, msg[2] if isinstance(msg[2], str) else None, str(msg[3]), args))
        elif kind == COMPLETION and len(msg) >= 4:
            error = None
            if msg[3] == 1:
                error = str(msg[4]) if len(msg) > 4 and msg[4] is not None else ""
            out.append(Message(kind, str(msg[2]), error=error))
        elif kind == CLOSE:
            out.append(Message(kind, error=str(msg[1]) if len(msg) > 1 and msg[1] else None))
        else:
            out.append(Message(kind))
    return out
