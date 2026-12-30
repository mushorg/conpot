# Copyright (C) 2026 MushMush Foundation
#
# This program is free software; you can redistribute it and/or
# modify it under the terms of the GNU General Public License
# as published by the Free Software Foundation; either version 2
# of the License, or (at your option) any later version.

"""Templates must not be able to run arbitrary code (#709)."""

import configparser
import glob
import os
import tomllib
from unittest import mock

import pytest

import conpot
from conpot.core.databus import ALLOWED_FUNCTION_PREFIXES, Databus
from conpot.core.log_worker import LogWorker
from conpot.protocols.http import command_responder
from conpot.protocols.proxy.proxy import (
    ALLOWED_DECODER_PREFIXES,
    Proxy,
    ProxyDecoder,
)
from conpot.utils.safe_eval import (
    MAX_SEQUENCE_LENGTH,
    UnsafeExpressionError,
    load_allowed_class,
    safe_eval,
)


def _shipped_mappings():
    pattern = os.path.join(
        os.path.dirname(conpot.__file__), "templates", "**", "*.toml"
    )
    values, functions = set(), set()
    for path in glob.glob(pattern, recursive=True):
        with open(path, "rb") as f:
            data = tomllib.load(f)
        mappings = data.get("core", {}).get("databus", {}).get("key_value_mappings", {})
        for mapping in mappings.values():
            if isinstance(mapping, dict):
                if "value" in mapping:
                    values.add(mapping["value"])
                if "function" in mapping:
                    functions.add(mapping["function"])
    return sorted(values), sorted(functions)


SHIPPED_VALUES, SHIPPED_FUNCTIONS = _shipped_mappings()


def test_shipped_templates_have_mappings():
    assert SHIPPED_VALUES
    assert SHIPPED_FUNCTIONS


@pytest.mark.parametrize("expression", SHIPPED_VALUES)
def test_shipped_value_expressions_are_allowed(expression):
    safe_eval(expression)


@pytest.mark.parametrize("path", SHIPPED_FUNCTIONS)
def test_shipped_functions_are_allowed(path):
    assert isinstance(load_allowed_class(path, ALLOWED_FUNCTION_PREFIXES), type)


def test_expression_results():
    assert safe_eval("'0.0.0.0'") == "0.0.0.0"
    assert safe_eval("340282366920938463463374607431768211455") == 2**128 - 1
    assert safe_eval("bytearray(32)") == bytearray(32)
    bits = safe_eval("[random.randint(0,1) for b in range(0,128)]")
    assert len(bits) == 128 and set(bits) <= {0, 1}
    assert 50.0 <= safe_eval("round(random.uniform(50.0, 59.99), 2)") <= 59.99
    assert len(safe_eval("time.strftime('%H:%M:%S', time.localtime())")) == 8
    assert safe_eval("1 if 2 > 1 else 0") == 1
    assert safe_eval("2 * 3") == 6
    assert safe_eval("'ab' * 3") == "ababab"
    assert safe_eval("[0] * 3") == [0, 0, 0]


@pytest.mark.parametrize(
    "expression",
    [
        "__import__('os').system('id')",
        "open('/etc/passwd').read()",
        "exec('1')",
        "eval('1')",
        "getattr(random, 'seed')",
        "().__class__.__bases__[0].__subclasses__()",
        "[c for c in ().__class__.__mro__]",
        "random.__dict__",
        "random.seed.__globals__",
        "random.randint.__self__",
        "random.SystemRandom()",
        "time.sleep(10)",
        "'abc'.upper()",
        "(lambda: 1)()",
        "2 ** 100000",
        "1 << 100000",
        "round(**{'number': 1})",
        "[x for x in range(3)][0]",
        "_secret",
        "undefined_name",
        "x := 1",
        "import os",
    ],
)
def test_unsafe_expressions_are_rejected(expression):
    with pytest.raises(UnsafeExpressionError):
        safe_eval(expression)


@pytest.mark.parametrize(
    "expression",
    [
        "[0 for b in range(0, {})]".format(MAX_SEQUENCE_LENGTH + 1),
        "bytearray({})".format(MAX_SEQUENCE_LENGTH + 1),
        "[0] * {}".format(MAX_SEQUENCE_LENGTH + 1),
        "'a' * {}".format(MAX_SEQUENCE_LENGTH + 1),
        "{} * 'ab'".format(MAX_SEQUENCE_LENGTH),
    ],
)
def test_sequence_size_is_bounded(expression):
    with pytest.raises(ValueError):
        safe_eval(expression)


@pytest.mark.parametrize(
    "path",
    [
        "os.system",
        "subprocess.Popen",
        "conpot.core.databus.Databus",
        # a module an emulator imports, not a class
        "conpot.emulators.misc.sysinfo.psutil",
        # a class an emulator module imports from elsewhere
        "conpot.emulators.plc.engine.Protocol",
        "conpot.emulators.misc._private.Thing",
        "Uptime",
    ],
)
def test_disallowed_function_paths_are_rejected(path):
    with pytest.raises(ValueError):
        load_allowed_class(path, ALLOWED_FUNCTION_PREFIXES)


def _template(mapping):
    return {"core": {"databus": {"key_value_mappings": {"key": mapping}}}}


def test_databus_rejects_unsafe_value():
    with pytest.raises(UnsafeExpressionError):
        Databus().initialize(_template({"value": "__import__('os').getcwd()"}))


def test_databus_rejects_function_outside_emulators():
    with pytest.raises(ValueError):
        Databus().initialize(_template({"function": "os.getcwd"}))


def test_databus_loads_allowed_value():
    databus = Databus()
    databus.initialize(_template({"value": "[0 for b in range(0,8)]"}))
    assert databus.get_value("key") == [0] * 8


def test_http_eval_key_uses_restricted_subset():
    databus = Databus()
    databus.initialize(_template("x"))
    with mock.patch.object(
        command_responder.conpot_core, "get_databus", return_value=databus
    ):
        ok = command_responder.substitute_template_fields(
            '<condata source="eval" key="1 + 1"/>'
        )
        unsafe = '<condata source="eval" key="__import__(\'os\').getcwd()"/>'
        refused = command_responder.substitute_template_fields(unsafe)
    assert ok == "2"
    assert refused == unsafe


def test_proxy_decoder_must_be_a_shipped_proxy_decoder():
    for decoder in ("os.system", "conpot.protocols.modbus.modbus_server.ModbusServer"):
        with pytest.raises(ValueError):
            Proxy("proxy", "127.0.0.1", 1, decoder)
    for decoder in (
        "conpot.protocols.kamstrup_meter.decoder_382.Decoder382",
        "conpot.protocols.proxy.ascii_decoder.AsciiDecoder",
    ):
        cls = load_allowed_class(decoder, ALLOWED_DECODER_PREFIXES, ProxyDecoder)
        assert isinstance(Proxy("proxy", "127.0.0.1", 1, decoder).decoder, cls)


def _hpfriends_config(channels):
    config = configparser.ConfigParser(interpolation=None)
    config.read_dict(
        {
            "common": {"sensorid": "default"},
            "hpfriends": {
                "enabled": "True",
                "host": "127.0.0.1",
                "port": "10000",
                "ident": "ident",
                "secret": "secret",
                "channels": channels,
            },
        }
    )
    return config


def _log_worker(config):
    session_manager = mock.Mock()
    return LogWorker(config, None, session_manager, None)


def test_hpfriends_channels_are_parsed_as_literal():
    with mock.patch("conpot.core.log_worker.HPFriendsLogger") as feeder:
        _log_worker(_hpfriends_config('["conpot.events", ]'))
    assert feeder.call_args.args[4] == ["conpot.events"]


def test_hpfriends_channels_do_not_run_code():
    # The literal parse fails; the sink stays disabled and conpot runs on.
    with mock.patch("conpot.core.log_worker.HPFriendsLogger") as feeder:
        worker = _log_worker(_hpfriends_config("__import__('os').getcwd()"))
    feeder.assert_not_called()
    assert worker.friends_feeder is None
