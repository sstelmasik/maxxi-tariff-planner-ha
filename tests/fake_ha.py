"""Minimal Home Assistant stand-ins for offline unit tests.

Installs stub ``homeassistant`` and ``voluptuous`` modules into
``sys.modules``; call :func:`install` before importing the
integration package. No sockets, threads or real HA APIs.
"""

import sys
import types
from pathlib import Path


class Abort(Exception):
    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


class ConfigFlow:
    configured_ids = set()

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__()

    async def async_set_unique_id(self, unique_id):
        self._unique_id = unique_id

    def _abort_if_unique_id_configured(self):
        if getattr(self, '_unique_id', None) in type(self).configured_ids:
            raise Abort('already_configured')

    def async_create_entry(self, title, data):
        type(self).configured_ids.add(getattr(self, '_unique_id', None))
        return {'type': 'create_entry', 'title': title, 'data': data}

    def async_show_form(self, step_id, data_schema=None, errors=None):
        return {
            'type': 'form',
            'step_id': step_id,
            'errors': dict(errors or {}),
        }


class ConfigEntry:
    pass


class HomeAssistant:
    pass


class ConfigEntryError(Exception):
    pass


class FakeConfig:
    def __init__(self, base):
        self._base = Path(base)
        self.currency = 'EUR'
        self.latitude = 52.0
        self.longitude = 13.0
        self.time_zone = 'Europe/Berlin'

    def path(self, *parts):
        return str(self._base.joinpath(*parts))


class FakeHttp:
    def __init__(self):
        self.static_paths = []

    async def async_register_static_paths(self, configs):
        for config in configs:
            self.static_paths.append(config)


class FakeServices:
    """Records service calls; ``handlers`` maps (domain, service)."""

    def __init__(self):
        self.calls = []
        self.handlers = {}

    def has_service(self, domain, service):
        return (domain, service) in self.handlers

    async def async_call(self, domain, service, data, **kwargs):
        self.calls.append(
            {
                'domain': domain,
                'service': service,
                'data': dict(data),
                'kwargs': dict(kwargs),
            }
        )
        handler = self.handlers.get((domain, service))
        if handler is None:
            raise RuntimeError('unknown service')
        result = handler(dict(data))
        return result


class FakeState:
    def __init__(self, entity_id, state, attributes):
        self.entity_id = entity_id
        self.state = state
        self.attributes = dict(attributes)


class FakeStates:
    def __init__(self):
        self._states = {}

    def set(self, entity_id, state, attributes):
        self._states[entity_id] = FakeState(entity_id, state, attributes)

    def get(self, entity_id):
        return self._states.get(entity_id)


class FakeUser:
    def __init__(self, is_admin=True):
        self.is_admin = is_admin


class FakeConnection:
    def __init__(self, is_admin=True):
        self.user = FakeUser(is_admin)
        self.results = []
        self.errors = []

    def send_result(self, msg_id, result):
        self.results.append((msg_id, result))

    def send_error(self, msg_id, code, message):
        self.errors.append((msg_id, code, message))


class FakeHass:
    def __init__(self, base, loop=None):
        self.loop = loop
        self.config = FakeConfig(base)
        self.services = FakeServices()
        self.states = FakeStates()
        self.http = FakeHttp()
        self.data = {}

    async def async_add_executor_job(self, func, *args):
        return func(*args)


TRACKED = []
PANELS = []
REMOVED_PANELS = []
WS_COMMANDS = []


def reset():
    """Clear per-lifecycle recording state between tests."""
    TRACKED.clear()
    PANELS.clear()
    REMOVED_PANELS.clear()
    WS_COMMANDS.clear()
    ConfigFlow.configured_ids = set()


def _make_voluptuous():
    vol = types.ModuleType('voluptuous')

    class _Marker(str):
        def __new__(cls, key, default=None):
            marker = super().__new__(cls, key)
            marker.default = default
            return marker

    def Required(key, default=None):
        return _Marker(key, default)

    def Optional(key, default=None):
        return _Marker(key, default)

    class In:
        def __init__(self, container):
            self.container = container

    def Schema(schema):
        def validate(value):
            return value

        return validate

    vol.Required = Required
    vol.Optional = Optional
    vol.In = In
    vol.Schema = Schema
    return vol


def _make_websocket_api():
    module = types.ModuleType('homeassistant.components.websocket_api')

    def websocket_command(schema):
        def decorator(func):
            func.ws_schema = schema
            return func

        return decorator

    def async_response(func):
        func.async_response = True
        return func

    def async_register_command(hass, handler):
        WS_COMMANDS.append(handler)

    module.websocket_command = websocket_command
    module.async_response = async_response
    module.async_register_command = async_register_command
    return module


def install():
    """Install stub modules; returns nothing (module-level state)."""
    TRACKED.clear()
    PANELS.clear()
    REMOVED_PANELS.clear()
    WS_COMMANDS.clear()
    ConfigFlow.configured_ids = set()

    homeassistant = types.ModuleType('homeassistant')
    sys.modules['homeassistant'] = homeassistant

    const = types.ModuleType('homeassistant.const')
    const.__version__ = '2026.11.0'
    sys.modules['homeassistant.const'] = const
    homeassistant.const = const

    core = types.ModuleType('homeassistant.core')
    core.HomeAssistant = HomeAssistant
    sys.modules['homeassistant.core'] = core
    homeassistant.core = core

    exceptions = types.ModuleType('homeassistant.exceptions')
    exceptions.ConfigEntryError = ConfigEntryError
    sys.modules['homeassistant.exceptions'] = exceptions
    homeassistant.exceptions = exceptions

    config_entries = types.ModuleType('homeassistant.config_entries')
    config_entries.ConfigEntry = ConfigEntry
    config_entries.ConfigFlow = ConfigFlow
    sys.modules['homeassistant.config_entries'] = config_entries
    homeassistant.config_entries = config_entries

    components = types.ModuleType('homeassistant.components')
    sys.modules['homeassistant.components'] = components
    homeassistant.components = components

    frontend = types.ModuleType('homeassistant.components.frontend')

    def async_remove_panel(hass, url_path):
        REMOVED_PANELS.append(url_path)

    frontend.async_remove_panel = async_remove_panel
    sys.modules['homeassistant.components.frontend'] = frontend
    components.frontend = frontend

    panel_custom = types.ModuleType('homeassistant.components.panel_custom')

    async def async_register_panel(hass, **kwargs):
        PANELS.append(kwargs)

    panel_custom.async_register_panel = async_register_panel
    sys.modules['homeassistant.components.panel_custom'] = panel_custom
    components.panel_custom = panel_custom

    websocket_api = _make_websocket_api()
    sys.modules['homeassistant.components.websocket_api'] = websocket_api
    components.websocket_api = websocket_api

    http = types.ModuleType('homeassistant.components.http')

    class StaticPathConfig:
        def __init__(self, url_path, path, cache_headers):
            self.url_path = url_path
            self.path = path
            self.cache_headers = cache_headers

    http.StaticPathConfig = StaticPathConfig
    sys.modules['homeassistant.components.http'] = http
    components.http = http

    helpers = types.ModuleType('homeassistant.helpers')
    sys.modules['homeassistant.helpers'] = helpers
    homeassistant.helpers = helpers

    event = types.ModuleType('homeassistant.helpers.event')

    def async_track_time_interval(hass, callback, interval):
        entry = {
            'hass': hass,
            'callback': callback,
            'interval': interval,
        }
        TRACKED.append(entry)

        def remove():
            if entry in TRACKED:
                TRACKED.remove(entry)

        return remove

    event.async_track_time_interval = async_track_time_interval
    sys.modules['homeassistant.helpers.event'] = event
    helpers.event = event

    sys.modules['voluptuous'] = _make_voluptuous()
