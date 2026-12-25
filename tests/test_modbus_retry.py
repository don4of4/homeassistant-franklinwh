"""Missed Modbus reads, against a real socket on localhost.

One failed read of the SOC block used to make all 13 local sensors unavailable
until the next poll, and the log did not say what had gone wrong.
"""

import asyncio
import logging
import socket
import struct
import time

import pytest
from conftest import run

from homeassistant.helpers.update_coordinator import UpdateFailed

from custom_components.franklin_wh import modbus

SOC, BATTERY, AC, EXTENDED = 1035, 1048, 72, 15500


def answer(addr, count):
    words = [0] * count
    if addr == SOC:
        words[2], words[3] = 505, 4000
    elif addr == BATTERY:
        words[0] = 1500
    elif addr == AC:
        words[3] = 1
    elif addr == EXTENDED:
        words[6], words[7] = 1500, 3
    body = struct.pack(f">{count}H", *words)
    return struct.pack(">HHHBBB", 1, 0, 3 + len(body), 1, 3, len(body)) + body


def refusal(code):
    return struct.pack(">HHHBBB", 1, 0, 3, 1, 0x83, code)


class Gate:
    """`faults[addr]` lists what happens to the first reads of that block.

    None closes the connection, "silent" never answers, "split" sends the
    answer in two pieces and bytes are sent instead of the answer.
    """

    def __init__(self, faults=None):
        self.faults = faults or {}
        self.reads = []

    async def serve(self, reader, writer):
        try:
            _, _, _, _, _, addr, count = struct.unpack(">HHHBBHH", await reader.readexactly(12))
            self.reads.append(addr)
            fault = self.faults[addr].pop(0) if self.faults.get(addr) else "none"
            if fault == "silent":
                await reader.read()  # until the client gives up
            elif fault == "split":
                data = answer(addr, count)
                writer.write(data[:5])
                await writer.drain()
                await asyncio.sleep(0.05)
                writer.write(data[5:])
            elif fault is not None:
                writer.write(answer(addr, count) if fault == "none" else fault)
        finally:
            writer.close()

    def poll(self):
        async def go():
            server = await asyncio.start_server(self.serve, "127.0.0.1", 0)
            port = server.sockets[0].getsockname()[1]
            try:
                return await modbus._read_all_registers("127.0.0.1", port)
            finally:
                server.close()

        return run(go())


def test_one_missed_soc_read_is_repeated():
    gate = Gate({SOC: [None]})
    assert gate.poll()["soc"] == 50.5
    assert gate.reads.count(SOC) == 2


@pytest.mark.parametrize(
    ("addr", "key"),
    [(BATTERY, "battery_power"), (AC, "grid_power"), (EXTENDED, "home_load")],
)
def test_the_other_blocks_are_repeated_too(addr, key):
    """These went missing without a message: the sensors just said unknown."""
    assert key in Gate({addr: [None]}).poll()


def test_an_unanswered_read_is_repeated(monkeypatch):
    monkeypatch.setattr(modbus, "MODBUS_TIMEOUT", 0.1)
    assert Gate({SOC: ["silent"]}).poll()["soc"] == 50.5


def test_an_answer_in_two_pieces_is_read_whole():
    gate = Gate({SOC: ["split"]})
    assert gate.poll()["soc"] == 50.5
    assert gate.reads.count(SOC) == 1


@pytest.mark.parametrize(
    ("fault", "reason"),
    [
        (None, "connection closed before the answer was complete"),
        ("silent", "connected, but no complete answer within 0.1 s"),
        (refusal(6), "refused with code 6"),
    ],
)
def test_a_lasting_failure_says_at_which_step(monkeypatch, fault, reason):
    monkeypatch.setattr(modbus, "MODBUS_TIMEOUT", 0.1)
    gate = Gate({SOC: [fault] * 10})
    with pytest.raises(UpdateFailed) as err:
        gate.poll()
    assert str(err.value) == f"Modbus: failed to read SOC (model 713): {reason}"
    assert gate.reads == [SOC] * modbus.MODBUS_ATTEMPTS


def test_a_refused_connection_is_named_without_the_address(caplog):
    caplog.set_level(logging.DEBUG)

    async def go():
        server = await asyncio.start_server(lambda r, w: None, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        server.close()
        await server.wait_closed()
        await modbus._read_all_registers("127.0.0.1", port)

    with pytest.raises(UpdateFailed) as err:
        run(go())
    assert str(err.value).endswith("could not connect: Connection refused")
    assert "127.0.0.1" not in caplog.text


def test_an_unknown_host_name_is_reported_as_such(monkeypatch):
    async def unknown(host, port):
        raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")

    monkeypatch.setattr(asyncio, "open_connection", unknown)
    with pytest.raises(UpdateFailed) as err:
        run(modbus._read_all_registers("agate.invalid", 502))
    assert str(err.value).endswith("could not connect: Name or service not known")


def test_a_block_the_gateway_does_not_have_is_asked_for_once():
    """Code 2 is "no such address"; repeating that on every poll is pointless."""
    gate = Gate({EXTENDED: [refusal(2)] * 10})
    data = gate.poll()
    assert "home_load" not in data and data["soc"] == 50.5
    assert gate.reads.count(EXTENDED) == 1


def test_retries_stop_when_the_window_is_over(monkeypatch):
    """A dead gateway must not use up the time a start-up has for the cloud."""
    monkeypatch.setattr(modbus, "MODBUS_TIMEOUT", 0.2)
    monkeypatch.setattr(modbus, "MODBUS_RETRY_WINDOW", 0.3)
    gate = Gate({addr: ["silent"] * 10 for addr in (BATTERY, AC, EXTENDED)})
    begin = time.monotonic()
    assert gate.poll()["soc"] == 50.5
    assert time.monotonic() - begin < 1.5
    # The window covers the whole poll: a second try for the first block only.
    assert gate.reads == [SOC, BATTERY, BATTERY, AC, EXTENDED]
