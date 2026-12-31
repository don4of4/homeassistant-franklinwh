"""A real Home Assistant with the integration set up in it, against fake devices.

Everything between a service call and the wire is the real thing: config entries,
the config flow, platforms, registries and states. Only the far ends are fakes: a
cloud behind httpx.MockTransport and an aGate on localhost sockets.
"""

import asyncio
from contextlib import asynccontextmanager
import struct
import tempfile
from types import MappingProxyType

import house as house_module
import httpx
from fake_cloud import FakeCloud, reply
from test_control_writes import Gateway
from test_local_gateway import FakeGate

from homeassistant import bootstrap, loader
from homeassistant.config_entries import ConfigEntries, ConfigEntry
from homeassistant.core import CoreState, HomeAssistant
from homeassistant.helpers import entity_registry as er

from custom_components.franklin_wh import DOMAIN

SERIAL = "SN987654321"
GATEWAY = "GW123456789"
FIRMWARE = "V10R01B04D00.001"  # fills its registers, up to where the serial starts
POLL = 301  # seconds; longer than any interval in the integration


@asynccontextmanager
async def home():
    """Start an empty Home Assistant. Its storage is gone afterwards."""
    with tempfile.TemporaryDirectory() as config_dir:
        hass = HomeAssistant(config_dir)
        loader.async_setup(hass)
        hass.config.skip_pip = True
        hass.config_entries = ConfigEntries(hass, {})
        # False is a failure; older versions return nothing.
        assert await bootstrap.async_load_base_functionality(hass) is not False
        hass.set_state(CoreState.running)
        try:
            yield hass
        finally:
            await hass.async_stop(force=True)


async def add_entry(hass, data, unique_id=None):
    """Add an entry as if it had been stored earlier, and set it up."""
    entry = ConfigEntry(
        data=data, discovery_keys=MappingProxyType({}), domain=DOMAIN, minor_version=1,
        options={}, source="user", subentries_data=(), title="FranklinWH",
        unique_id=unique_id, version=1,
    )
    await hass.config_entries.async_add(entry)
    await hass.async_block_till_done()
    return entry


async def pass_time(hass, seconds=POLL):
    """Run the timers that are due within `seconds`, without waiting for them."""
    loop = hass.loop
    due = loop.time() + seconds
    for timer in list(loop._scheduled):
        if not timer.cancelled() and timer.when() <= due:
            timer._run()
            timer.cancel()
    await hass.async_block_till_done(wait_background_tasks=True)  # polls are those


def entities(hass):
    """{unique id: (entity id, friendly name)} of everything in the registry."""
    return {
        e.unique_id: (e.entity_id, hass.states.get(e.entity_id).name)
        for e in er.async_get(hass).entities.values()
    }


async def call(hass, action, entity_id, **data):
    """Call an action the way an automation does."""
    await hass.services.async_call(
        *action.split("."), {"entity_id": entity_id} | data, blocking=True
    )


def state(hass, entity_id):
    found = hass.states.get(entity_id)
    assert found is not None, f"no {entity_id} among {sorted(hass.states.async_entity_ids())}"
    return found.state


# -- the cloud ----------------------------------------------------------------


class Site(Gateway):
    """A gateway behind the cloud that carries out what it is sent."""

    def __init__(self, **options):
        super().__init__(**options)
        self.down = False
        self.server = None  # the FakeCloud, once running
        self.export = {
            "gridFeedMaxFlag": 1, "gridFeedMax": 5.0, "globalGridDischargeMax": 0.0,
            "gridMax": 48.0, "peakDemandGridMax": None,
        }
        self.modes = {
            "currendId": 70189, "stromEn": 1,
            "list": [
                {"id": 70189, "workMode": 1, "soc": 35.0, "oldIndex": 3, "editSocFlag": True},
                {"id": 70190, "workMode": 2, "soc": 20.0, "oldIndex": 2, "editSocFlag": True},
                {"id": 70191, "workMode": 3, "soc": 100.0, "oldIndex": 1, "editSocFlag": False},
            ],
        }
        self.tou = [self.modes]
        for n, name in enumerate(("Pump", "Oven", "Car"), 1):
            self.circuits[f"Sw{n}Name"] = name
        self.writes = []  # (endpoint, what was sent)

    def __call__(self, request):
        if self.down:
            raise httpx.ReadTimeout("")
        if request.headers.get("loginToken") != self.server.token:
            return None  # a login, or a request that FakeCloud refuses
        endpoint = request.url.path.rsplit("/", 1)[-1]
        if endpoint == "updateSocV2":
            sent = dict(request.url.params)
            self.writes.append((endpoint, sent))
            self.profile(sent["workMode"])["soc"] = float(sent["soc"])
            return reply({})
        before = len(self.sent)
        answer = super().__call__(request)
        for sent in self.sent[before:]:
            self.writes.append((endpoint, sent))
            if endpoint == "updateTouMode":
                self.modes["currendId"] = int(sent["currendId"])
                self.profile(sent["workMode"])["soc"] = float(sent["soc"])
            elif endpoint == "setPowerControlV2":
                self.export = {k: v for k, v in sent.items() if k not in ("gatewayId", "lang")}
        return answer

    def profile(self, work_mode):
        return next(p for p in self.modes["list"] if p["workMode"] == int(work_mode))


def use_cloud(monkeypatch, site=None, **options):
    """Put a FakeCloud where Home Assistant's httpx clients connect to; return it."""
    from homeassistant.helpers import httpx_client

    from custom_components.franklin_wh import api

    server = FakeCloud(override=site, **options)
    if site is not None:
        site.server = server

    def connect(*args, **kwargs):
        return httpx.AsyncClient(transport=httpx.MockTransport(server))

    monkeypatch.setattr(httpx_client, "create_async_httpx_client", connect)
    # What the config flow uses before any entry exists. monkeypatch also undoes
    # what get_shared_client() sets here.
    monkeypatch.setattr(api.HttpClientFactory, "factory", connect)
    return server


# -- the aGate ----------------------------------------------------------------


def text(value, registers):
    return list(struct.unpack(f">{registers}H", value.encode().ljust(registers * 2, b"\0")))


# A power-flow reply: the fields of a real one, with other numbers. Power in W.
FLOW = {
    "mode": 70189, "run_status": 2, "name": "TOU", "electricity_type": 1, "slaver_stat": 1,
    "elecnet_state": 0, "p_uti": 5120, "p_sun": 0, "p_gen": 1500, "p_fhp": -3000, "p_load": 2120,
    "kwh_uti_in": 59.3, "kwh_uti_out": 0.025, "kwh_sun": 12.5, "kwh_gen": 1.25,
    "kwh_fhp_di": 22.6, "kwh_fhp_chg": 36.6, "kwh_load": 58.1, "soc": 71.5, "t_amb": 21,
    "main_sw": [1, 0, 0], "pro_load": [0, 0, 0], "genStat": 2, "offgridreason": 0,
}


class Agate(FakeGate):
    """Modbus registers and the local protocol, on two localhost ports."""

    def __init__(self, **options):
        super().__init__(**options)
        self.modbus_down = False
        self.modbus_reads = []
        self.power = FLOW | {}  # None: no answer
        self.registers = {
            0: list(struct.unpack(">2H", b"SunS")),
            4: text("FranklinWH", 16) + text("aGate X", 16) + [0] * 8
            + text(FIRMWARE, 8) + text(SERIAL, 16) + [0] * 2,
            1035: [0, 0, 505, 4000, 0, 0, 0],
            1048: [1500],
            72: [0] * 50,
            15500: [0] * 15,
        }
        ac, extended = self.registers[72], self.registers[15500]
        ac[3], ac[8], ac[13], ac[14], ac[16], ac[33], ac[34] = 1, 0xFF38, 2401, 1203, 59980, 215, 312
        extended[2], extended[6], extended[7], extended[8] = 700, 2000, 3, 35

    def _reply(self, frame):
        replies = super()._reply(frame)
        if frame.cmd_type == 1301:
            return [(1302, self.power)] if self.power is not None else []
        return replies

    async def _modbus(self, reader, writer):
        try:
            _, _, _, _, _, addr, count = struct.unpack(">HHHBBHH", await reader.readexactly(12))
            self.modbus_reads.append(addr)
            if self.modbus_down:
                return
            words = self.registers.get(addr)
            if words is None:
                writer.write(struct.pack(">HHHBBB", 1, 0, 3, 1, 0x83, 2))
                return
            body = struct.pack(f">{count}H", *words[:count])
            writer.write(struct.pack(">HHHBBB", 1, 0, 3 + len(body), 1, 3, len(body)) + body)
        except asyncio.IncompleteReadError:
            pass  # hung up without asking
        finally:
            writer.close()

    @asynccontextmanager
    async def listen(self, monkeypatch):
        """Yield the entry data that leads to this aGate."""
        from custom_components.franklin_wh import local as local_module, modbus

        modbus_server = await asyncio.start_server(self._modbus, "127.0.0.1", 0)
        local_server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        monkeypatch.setattr(modbus, "_LAST_RESOLVED", {})
        local_port = local_server.sockets[0].getsockname()[1]

        class Nearby(local_module.LocalGateway):
            """The real client, on our port and without a pause before it confirms."""

            def __init__(self, host, **options):
                super().__init__(host, local_port, **options)

            async def set_mode(self, mode):
                await super().set_mode(mode, confirm_delay=0)

        monkeypatch.setattr(local_module, "LocalGateway", Nearby)
        try:
            yield {
                "host": "127.0.0.1", "port": modbus_server.sockets[0].getsockname()[1],
                "serial": SERIAL, "model": "aGate X", "firmware": FIRMWARE,
            }
        finally:
            modbus_server.close()
            local_server.close()


LOGIN = {"username": "user@example.com", "password": "pw"}
CLOUD = {**LOGIN, "gateway_id": GATEWAY}


@asynccontextmanager
async def running(monkeypatch, kind, site=None, agate=None, **extra):
    """Yield (hass, entry) with one entry of connection type `kind` set up."""
    agate = agate or Agate()
    use_cloud(monkeypatch, site or Site())
    async with home() as hass, agate.listen(monkeypatch) as local:
        data = {"connection_type": kind}
        data |= local if kind != "cloud" else {}
        data |= CLOUD if kind != "modbus" else {}
        yield hass, await add_entry(hass, data | extra)


@asynccontextmanager
async def living(monkeypatch, kind, house, **extra):
    """Yield (hass, entry) for a simulated house (house.py) with one entry set up."""
    from homeassistant.helpers import httpx_client

    from custom_components.franklin_wh import api, local as local_module, modbus

    monkeypatch.setattr(httpx_client, "create_async_httpx_client", house.connect)
    monkeypatch.setattr(api.HttpClientFactory, "factory", house.connect)
    monkeypatch.setattr(modbus, "_LAST_RESOLVED", {})
    async with home() as hass, house.listen() as (modbus_port, local_port):

        class Nearby(local_module.LocalGateway):
            def __init__(self, host, **options):
                super().__init__(host, local_port, **options)

            async def set_mode(self, mode):
                await super().set_mode(mode, confirm_delay=0)

        monkeypatch.setattr(local_module, "LocalGateway", Nearby)
        data = {"connection_type": kind}
        if kind != "cloud":
            data |= {"host": "127.0.0.1", "port": modbus_port, "serial": house_module.SERIAL,
                     "model": "aGate X", "firmware": house_module.FIRMWARE}
        if kind != "modbus":
            data |= {"username": house_module.USER, "password": house_module.PASSWORD,
                     "gateway_id": house_module.SERIAL}
        yield hass, await add_entry(hass, data | extra)
