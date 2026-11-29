"""Constants for the MaxxiCharge tariff planner integration."""

DOMAIN = 'maxxi_tariff_planner'
CONF_READONLY_APP_ACCESS = 'readonly_app_access'

DATA_DIR_NAME = '.maxxi_tariff_planner'
RUNTIME_FILE = 'runtime.json'

WS_TYPE = 'maxxi_tariff_planner/panel'
WS_ACTIONS = frozenset(
    {'read', 'settings', 'auto', 'edit', 'skip', 'apply'}
)

ASSETS_URL = '/maxxi-tariff-planner-assets'
PANEL_JS_VERSION = '1.0.0-rc1.1'
READER_TIMEOUT = 20
