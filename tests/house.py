"""A simulated house: one gateway with one state, reached in three ways.

The cloud, the aGate's local protocol and its Modbus registers all answer from
the same state, in the format of the recorded replies in recorded/. So a change
made one way shows up the others, as it does in a real house, and the settings
keep what was written to them.

What real systems do wrong can be switched on:
  delay[call] = seconds   answers late; the change is made before the answer
  ignores.add(call)       accepts a change and does not carry it out
  stale = n               the next n reads in the cloud show the state before
                          the last change
  zeros = True            the local protocol reports only zeros, as one aGate
                          does for minutes after a mode change
  cloud_down, local_down  no answer at all
"""

import asyncio
from contextlib import asynccontextmanager
from copy import deepcopy
import json
import pathlib
import struct
from urllib.parse import parse_qsl

import httpx

from custom_components.franklin_wh import local

RECORDED = json.loads(
    (pathlib.Path(__file__).parent / "recorded" / "agate_x.json").read_text(encoding="utf-8")
)
SERIAL = "SN0000000001"
FIRMWARE = "V10R01B04D00"
USER, PASSWORD = "demo@example.com", "demo"
BACKUP = 3  # workMode and scheduling_type alike
_MODBUS_MODE = {1: 3, 2: 2, 3: 1}  # workMode: register 15507


def _text(value, registers):
    return list(struct.unpack(f">{registers}H", value.encode().ljust(registers * 2, b"\0")))


class House:
    """The state, and the three ways to reach it."""

    def __init__(self):
        cloud = deepcopy(RECORDED["cloud"])
        self.settings = {
            "tou": cloud["getGatewayTouListV2"],
            "export": cloud["getPowerControlSetting"],
            "circuits": cloud["387"],
        }
        self.settings["tou"]["list"].insert(1, self.settings["tou"]["list"][0] | {
            "id": 70190, "workMode": 2, "oldIndex": 2, "name": "Self Consumption", "soc": 20.0,
        })
        for circuit, name in zip(self.settings["circuits"]["smartSwitch"], ("Pump", "Oven", "Car")):
            circuit |= {"name": name, "openAction": 1, "openStatus": 1}
        self._recorded = cloud
        self._before = deepcopy(self.settings)
        # kW and kWh. The grid is what is left over.
        self.solar, self.battery, self.load, self.generator = 3.2, 1.1, 5.0, 0.0
        self.soc = 71.5
        self.totals = {
            "kwh_uti_in": 12.345, "kwh_uti_out": 1.5, "kwh_sun": 18.25, "kwh_gen": 0.0,
            "kwh_fhp_di": 6.125, "kwh_fhp_chg": 7.25, "kwh_load": 27.97,
        }
        self.token = None
        self.logins = 0
        self.calls = []  # what was asked, in order
        self.delay, self.ignores = {}, set()
        self.stale = 0
        self.zeros = self.cloud_down = self.local_down = False

    # -- the state --------------------------------------------------------------

    @property
    def grid(self):
        """Power from the grid in kW; negative while exporting."""
        return round(self.load - self.solar - self.battery - self.generator, 3)

    def profile(self, work_mode=None):
        """The profile of a mode, or the active one."""
        tou = self.settings["tou"]
        return next(
            p for p in tou["list"]
            if (p["workMode"] == work_mode if work_mode else p["id"] == tou["currendId"])
        )

    def circuit(self, number):
        """Whether circuit 1, 2 or 3 is on."""
        return self.settings["circuits"]["smartSwitch"][number - 1]["openAction"] == 2

    def change(self, call, act):
        """Carry out a change, unless the house ignores this kind."""
        if call not in self.ignores:
            self._before = deepcopy(self.settings)
            act()

    def new_day(self):
        """Midnight."""
        self.totals = dict.fromkeys(self.totals, 0.0)

    # -- the cloud ----------------------------------------------------------------

    async def __call__(self, request):
        """Handler for httpx.MockTransport."""
        call = request.url.path.rsplit("/", 1)[-1]
        body = request.content.decode()
        if call == "sendMqtt":
            command = json.loads(body)
            call = str(command["cmdType"])
        if self.cloud_down:
            raise httpx.ConnectTimeout("")
        self.calls.append(call)
        if call == "appUserOrInstallerLogin":
            self.logins += 1
            self.token = f"TOKEN{self.logins}"
            return self._reply({"token": self.token})
        if self.token is None or request.headers.get("loginToken") != self.token:
            return self._reply(code=401, message="gateway:invalid token!")
        if call.isdigit():
            area = self._command(call, command["dataArea"])
            result = None if area is None else {"cmdType": int(call) + 1, "dataArea": json.dumps(area)}
        else:
            result = self._endpoint(call, dict(request.url.params), body)
        await asyncio.sleep(self.delay.get(call, 0))
        if result is None:
            return self._reply(code=181, message="operation without permission")
        return self._reply(result)

    @staticmethod
    def _reply(result=None, code=200, message="Query success!"):
        return httpx.Response(200, json={"code": code, "message": message, "result": result})

    def _shown(self, name):
        """The settings as the cloud has them, which can be out of date."""
        if self.stale > 0:
            self.stale -= 1
            return self._before[name]
        return self.settings[name]

    def _endpoint(self, call, params, body):
        if call == "getHomeGatewayList":
            return [self._recorded[call][0] | {"id": SERIAL, "name": "Demo house"}]
        if call == "getDeviceCompositeInfo":
            recorded = self._recorded[call]
            return recorded | {"runtimeData": recorded["runtimeData"] | self._flow(1)}
        if call == "getGatewayTouListV2":
            return self._shown("tou")
        if call == "getPowerControlSetting":
            return self._shown("export")
        if call == "updateTouMode":
            sent = dict(parse_qsl(body))

            def select():
                self.settings["tou"]["currendId"] = int(sent["currendId"])
                self.profile()["soc"] = float(sent["soc"])

            self.change(call, select)
            return {}
        if call == "updateSocV2":
            self.change(call, lambda: self.profile(int(params["workMode"])).update(
                soc=float(params["soc"])
            ))
            return {}
        if call == "setPowerControlV2":
            sent = {k: v for k, v in json.loads(body).items() if k in self.settings["export"]}
            self.change(call, lambda: self.settings["export"].update(sent))
            return {}
        return self._recorded.get(call)

    def _command(self, call, area):
        if call == "387":
            if area["opt"] == 1:
                self.change(call, lambda: self.settings["circuits"].update(
                    smartSwitch=area["smartSwitch"], merge=area["merge"]
                ))
                return {"opt": 1, "result": 0}
            return self._shown("circuits")
        if call == "311":
            shown = self._shown("circuits")
            status = self._recorded[call] | {"SwMerge": int(any(shown["merge"]))}
            for circuit in shown["smartSwitch"]:
                n = circuit["index"]
                on = circuit["openAction"] == 2
                status |= {f"Sw{n}Name": circuit["name"], f"Sw{n}Mode": int(on), f"Sw{n}ProLoad": int(not on)}
            return status
        if call == "203":
            return self._recorded[call] | self._flow(1)
        return self._recorded.get(call)

    def _flow(self, kilowatt):
        """What the cloud (kW) and the aGate (W) both report about power and energy."""
        power = {
            "p_uti": self.grid, "p_sun": self.solar, "p_gen": self.generator,
            "p_fhp": self.battery, "p_load": self.load,
        }
        if kilowatt != 1:
            power = {k: round(v * kilowatt) for k, v in power.items()}
        active = self.profile()
        return power | self.totals | {
            "soc": self.soc, "mode": active["id"], "name": active["name"],
            "genStat": 2 if self.generator else 1,
            "pro_load": [int(not self.circuit(n)) for n in (1, 2, 3)],
        }

    # -- the aGate ----------------------------------------------------------------

    def _local(self, command, area):
        recorded = RECORDED["local"]
        tou = self.settings["tou"]
        if command == 1101:
            return recorded["1101"] | {"IBG_SN": SERIAL, "APP_VER": "V10R81B42D00"}
        if command == 1301:
            flow = recorded["1301"] | self._flow(1000)
            if self.zeros:
                flow = {k: 0 if isinstance(v, (int, float)) else v for k, v in flow.items()}
            return flow
        if command == 1725:
            return recorded["1725"] | {"current_id": tou["currendId"], "list": [
                {"id": p["id"], "name": p["name"], "electricity_type": 1,
                 "reserved_soc": int(p["soc"]), "scheduling_type": p["workMode"]}
                for p in tou["list"]
            ]}
        if command == 1727:
            self.change("1727", lambda: tou.update(currendId=area["current_id"]))
            return {"opt": 3, "result": 0}
        return None

    async def serve_local(self, reader, writer):
        """The local protocol, for asyncio.start_server."""
        buffer = local.FrameBuffer()
        try:
            while chunk := await reader.read(8192):
                for frame in buffer.feed(chunk):
                    if self.local_down:
                        return
                    self.calls.append(f"local {frame.cmd_type}")
                    answer = self._local(frame.cmd_type, frame.data_area)
                    await asyncio.sleep(self.delay.get(f"local {frame.cmd_type}", 0))
                    code = 9999 if answer is None else frame.cmd_type + 1
                    writer.write(local.encode_frame(code, SERIAL, answer or {"result": 1}))
                    await writer.drain()
        except ConnectionError:
            pass
        finally:
            writer.close()

    def registers(self):
        """{start: registers} of the blocks the aGate has."""
        blocks = {int(start): list(words) for start, words in RECORDED["modbus"].items()}
        ac, extended = blocks[72], blocks[15500]
        signed = lambda kw: round(kw * 1000) & 0xFFFF  # noqa: E731
        active = self.profile()
        blocks[1035][2] = round(self.soc * 10)
        blocks[1048][0] = signed(self.battery)
        ac[3], ac[8] = 1, signed(self.grid)
        extended[2], extended[6] = signed(self.solar), signed(self.load)
        extended[7], extended[8] = _MODBUS_MODE[active["workMode"]], int(active["soc"])
        blocks[0] = _text("SunS", 2)
        blocks[4] = (
            _text("FranklinWH", 16) + _text("aGate X", 16) + [0] * 8
            + _text(FIRMWARE, 8) + _text(SERIAL, 16) + [0] * 2
        )
        return blocks

    async def serve_modbus(self, reader, writer):
        """Modbus TCP, for asyncio.start_server. One request per connection."""
        try:
            *_, start, count = struct.unpack(">HHHBBHH", await reader.readexactly(12))
            if self.local_down:
                return
            words = self.registers().get(start)
            if words is None:
                writer.write(struct.pack(">HHHBBB", 1, 0, 3, 1, 0x83, 2))
                return
            data = struct.pack(f">{count}H", *words[:count])
            writer.write(struct.pack(">HHHBBB", 1, 0, 3 + len(data), 1, 3, len(data)) + data)
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()

    @asynccontextmanager
    async def listen(self, modbus_port=0, local_port=0):
        """Open both ports of the aGate on localhost; yield their numbers."""
        async with (
            await asyncio.start_server(self.serve_modbus, "127.0.0.1", modbus_port) as modbus,
            await asyncio.start_server(self.serve_local, "127.0.0.1", local_port) as gate,
        ):
            yield tuple(s.sockets[0].getsockname()[1] for s in (modbus, gate))

    def connect(self, *args, **kwargs):
        """Stands in for httpx.AsyncClient: a client whose cloud is this house."""
        return httpx.AsyncClient(transport=httpx.MockTransport(self))
