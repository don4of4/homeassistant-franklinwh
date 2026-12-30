"""The local connection when the aGate sends something odd or goes away."""

import pytest
from conftest import run
from test_local_gateway import BACKUP, SN, TOU, FakeGate, with_gate

from custom_components.franklin_wh import local


def damaged(frame):
    """The same frame with a comma where a colon belongs; braces still balance."""
    head = frame.index(b'",') + 2  # where the clear text ends
    seed = (frame[head] - 0x22) & 0xFF
    plain = bytes((b - seed - i) & 0xFF for i, b in enumerate(frame[head:]))
    plain = plain.replace(b'"type":', b'"type",', 1)
    return frame[:head] + bytes((b + seed + i) & 0xFF for i, b in enumerate(plain))


def test_a_damaged_frame_does_not_take_the_next_one_with_it():
    good = local.encode_frame(1726, SN, {"current_id": 5})
    bad = damaged(local.encode_frame(1302, SN, {"soc": 1}))
    frames = local.FrameBuffer().feed(bad + good)
    assert [(f.cmd_type, f.data_area) for f in frames] == [(1726, {"current_id": 5})]


def test_a_gateway_that_hangs_up_during_the_login_is_a_login_failure():
    class HangsUp(FakeGate):
        async def _serve(self, reader, writer):
            await reader.read(1)
            writer.close()

    with pytest.raises(local.LocalGatewayError) as err:
        with_gate(HangsUp(), lambda gw: gw.read_mode())
    assert err.value.stage == "login"


def test_a_missed_read_while_confirming_is_repeated_but_the_change_is_not():
    class MissesOne(FakeGate):
        missed = False

        def _reply(self, frame):
            changed = any(cmd == 1727 for cmd, _ in self.requests)
            if frame.cmd_type == 1725 and changed and not self.missed:
                self.missed = True
                return [(9999, {"result": 1})]
            return super()._reply(frame)

    gate = MissesOne()
    with_gate(gate, lambda gw: gw.set_mode("emergency_backup", confirm_delay=0.01))
    assert gate.missed and gate.current == BACKUP
    assert [cmd for cmd, _ in gate.requests].count(1727) == 1


@pytest.mark.parametrize("bad_id", [None, "", "n/a"])
def test_a_programme_without_a_usable_id_is_not_selected(bad_id):
    gate = FakeGate(programmes=[
        {"id": TOU, "reserved_soc": 35, "scheduling_type": 1},
        {"id": bad_id, "reserved_soc": 100, "scheduling_type": 3},
    ])
    with pytest.raises(local.LocalGatewayError) as err:
        with_gate(gate, lambda gw: gw.set_mode("emergency_backup"))
    assert err.value.stage == "unsupported"
    assert 1727 not in [cmd for cmd, _ in gate.requests]


def test_a_programme_id_sent_as_text_is_confirmed_all_the_same():
    class Texts(FakeGate):
        def _reply(self, frame):
            return [
                (cmd, data | {"current_id": str(data["current_id"])} if "current_id" in data else data)
                for cmd, data in super()._reply(frame)
            ]

    gate = Texts()
    with_gate(gate, lambda gw: gw.set_mode("emergency_backup", confirm_delay=0.01))
    assert gate.current == BACKUP


def test_an_unreadable_reserve_does_not_hide_the_mode():
    gate = FakeGate(programmes=[{"id": TOU, "reserved_soc": "n/a", "scheduling_type": 1}])
    assert with_gate(gate, lambda gw: gw.read_mode()) == ("time_of_use", None)


def test_an_empty_mode_list_reads_as_unknown():
    class Empty(FakeGate):
        def _reply(self, frame):
            return [(1726, None)] if frame.cmd_type == 1725 else super()._reply(frame)

    assert with_gate(Empty(), lambda gw: gw.read_mode()) == (None, None)
