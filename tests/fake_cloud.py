"""A stand-in for the FranklinWH cloud that behaves like the real one on logins.

One token per account is valid at a time: a login invalidates the one before.
The real client talks to it through httpx.MockTransport, so nothing is patched
between the integration and the wire.
"""

import asyncio
import json

import httpx

from custom_components.franklin_wh import api

LOGIN = "appUserOrInstallerLogin"
STATS = (
    "p_sun p_gen genStat p_fhp p_uti p_load soc kwh_fhp_chg kwh_fhp_di "
    "kwh_uti_in kwh_uti_out kwh_sun kwh_gen kwh_load"
).split()
USAGE = (
    "SW1ExpPower SW2ExpPower CarSWPower SW1ExpEnergy SW2ExpEnergy "
    "CarSWExpEnergy CarSWImpEnergy"
).split()


def reply(result=None, code=200, message=""):
    return httpx.Response(200, json={"code": code, "message": message, "result": result})


class FakeCloud:
    """`override(request)` may return a response, raise, or return None to pass."""

    def __init__(self, password="right", override=None):
        self.password_ok = password == "right"
        self.override = override
        self.logins = 0
        self.token = None
        self.requests = []
        self.gateways = ["GW123456789"]  # on the account

    def client(self, gateway="GW123", fetcher=None):
        return api.Client(fetcher or api.TokenFetcher("user@example.com", "pw"), gateway)

    async def __call__(self, request):
        path = request.url.path
        self.requests.append(path.rsplit("/", 1)[-1])
        token = self.token
        await asyncio.sleep(0.001)  # let parallel requests overlap
        if self.override and (answer := self.override(request)) is not None:
            return answer
        if path.endswith(LOGIN):
            self.logins += 1
            if not self.password_ok:
                return reply(code=400, message="Incorrect password, you still have 2 chances to enter.")
            self.token = f"TOKEN{self.logins}"
            return reply({"token": self.token})
        if token is None or request.headers["loginToken"] != token:
            return reply(code=401, message="login again")
        if path.endswith("sendMqtt"):
            command = json.loads(request.content)["cmdType"]
            if command == 387:  # not answered by gateways without it
                raise httpx.ReadTimeout("")
            area = {
                203: {"pro_load": [1, 0, 0], "name": "TOU"},
                311: {"SwMerge": 0, "touMinSoc": 35},
                353: dict.fromkeys(USAGE, 0),
            }[command]
            return reply({"dataArea": json.dumps(area)})
        if path.endswith("getHomeGatewayList"):
            return reply([{"id": g, "name": f"{g} home", "status": 1} for g in self.gateways])
        if path.endswith("getDeviceCompositeInfo"):
            return reply({"runtimeData": dict.fromkeys(STATS, 0)})
        if path.endswith("getGatewayTouListV2"):
            return reply({"currendId": 7, "stromEn": 0, "list": [
                {"id": 7, "workMode": 1, "soc": 35, "oldIndex": 3},
                {"id": 8, "workMode": 3, "soc": 100, "oldIndex": 1},
            ]})
        if path.endswith("getPowerControlSetting"):
            return reply({"gridFeedMaxFlag": 1, "gridFeedMax": 5.0})
        return reply({})
