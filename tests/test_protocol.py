from __future__ import annotations

import msgpack
import pytest

from ting_recorder import decode, signalr

from .fakes import categorical_frame, combo_frame, utc


def test_varint_round_trip():
    for n in (0, 1, 127, 128, 300, 16384, 2_000_000):
        body = b"x" * n
        assert list(signalr.split(signalr.varint(n) + body)) == [body]


def test_split_several_and_truncated():
    a, b = signalr.ping(), signalr.frame([3, {}, "1", 2])
    assert len(list(signalr.split(a + b))) == 2
    with pytest.raises(signalr.ProtocolError):
        list(signalr.split((a + b)[:-1]))


def test_handshake():
    assert signalr.parse_handshake(b"{}\x1e") == b""
    assert signalr.parse_handshake(b"{}\x1e" + signalr.ping()) == signalr.ping()
    with pytest.raises(signalr.ProtocolError):
        signalr.parse_handshake(b'{"error":"no"}\x1e')


def test_decode_messages():
    msgs = signalr.decode(signalr.frame([3, {}, "7", 1, "Unauthorized"]) + signalr.frame([7, "bye", False])
                          + signalr.ping())
    assert msgs[0].kind == signalr.COMPLETION and msgs[0].invocation_id == "7" and msgs[0].error == "Unauthorized"
    assert msgs[1].kind == signalr.CLOSE and msgs[1].error == "bye"
    assert msgs[2].kind == signalr.PING
    ok = signalr.decode(signalr.frame([3, {}, "8", 2]))[0]
    assert ok.error is None


def test_combo_by_key():
    msg = signalr.decode(combo_frame("TNG1", utc(2026, 11, 9, 12, 0, 0), 121.4, 17, 124.0, 118.0))[0]
    (c,) = decode.readings("TNG1", msg.target, msg.args)
    assert (c.voltage, c.hifi, c.volt_hi, c.volt_lo) == (121.4, 17, 124.0, 118.0)
    assert c.ts_ms == 1794225600000


def test_combo_as_blob_and_iso_time():
    blob = msgpack.packb({"Voltage": 120.0, "DataTimeUtc": "2026-11-09T12:00:00.2500000Z"})
    (c,) = decode.readings("TNG1", decode.COMBO_TARGET, [blob])
    assert c.ts_ms == 1794225600250 and c.hifi is None


def test_combo_rejects_bad_values():
    with pytest.raises(decode.Discarded):
        decode.readings("TNG1", decode.COMBO_TARGET, [{"Voltage": 0, "DataTimeUtc": utc(2026, 1, 1)}])
    with pytest.raises(decode.Discarded):
        decode.readings("TNG1", decode.COMBO_TARGET, [{"Voltage": 120}])
    with pytest.raises(decode.Discarded):
        decode.readings("TNG1", decode.COMBO_TARGET, ["not a map"])


def test_categorical_strings_and_filters():
    t = utc(2026, 11, 9, 12)
    msg = signalr.decode(categorical_frame([("frequency", "60.0012", t), ("thdAvg", "0.043", t),
                                            ("thdMax", "7", t), ("other", "1", t)]))[0]
    out = decode.readings("TNG1", msg.target, msg.args)
    assert [(r.name, r.value) for r in out] == [("frequency", 60.0012), ("thdAvg", 0.043)]


def test_dotnet_seven_digit_time():
    assert decode.parse_time("2026-11-09T12:00:00.1234567+00:00") == 1794225600123
    assert decode.parse_time("0001-01-01T00:00:00") is not None
    assert decode.parse_time("garbage") is None


def test_ignored_targets():
    assert decode.readings("TNG1", "updateGraphMulti", [[]]) == []
