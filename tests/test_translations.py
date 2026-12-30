"""The set-up dialog needs translations/en.json.

Home Assistant does not read strings.json for a custom integration. Without the
other file the dialog showed raw keys such as gateway_id and invalid_auth.
"""

import json
import pathlib

from conftest import run

from custom_components import franklin_wh
from custom_components.franklin_wh import config_flow

PACKAGE = pathlib.Path(franklin_wh.__file__).parent


def load(name):
    return json.loads((PACKAGE / name).read_text(encoding="utf-8"))


def test_the_translation_file_is_a_copy_of_strings_json():
    assert load("translations/en.json") == load("strings.json")


def test_every_field_of_the_dialog_has_a_label():
    steps = load("translations/en.json")["config"]["step"]
    flow = config_flow.FranklinWHConfigFlow()
    for step in ("user", "modbus", "cloud", "gateway"):
        form = run(getattr(flow, f"async_step_{step}")())
        assert {str(key) for key in form["data_schema"].schema} == set(steps[step]["data"]), step
