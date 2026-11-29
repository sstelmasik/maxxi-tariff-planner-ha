APP_MAPPING_SOURCE = "maxxicharge_android_1.4.3"
PHYSICAL_SEMANTICS_VERIFIED = False

LIVE_FIELD_SPECS = (
    ("pv_power", 0, "W", 1),
    ("house_power", 1, "W", 1),
    ("soc", 2, "%", 1),
    ("grid_power", 3, "W", 1),
    ("ccu_power", 4, "W", 1),
    ("temperature_raw", 5, "unverified", 1),
)

STORAGE_FIELD_SPECS = (
    ("capacity", 0, "kWh", 1000),
    ("stored_energy", 1, "kWh", 1000),
    ("soc", 2, "%", 1),
    ("input_or_pv_power", 3, "W", 1),
    ("output_power", 4, "W", 1),
    ("voltage", 5, "V", 1000),
    ("pv_today", 6, "kWh", 1000),
)

MAPPING_NOTES = (
    "Names and units follow app displays, not verified physical boundaries.",
    "Signed grid power: positive import, negative export in the app.",
    "Signed CCU power: positive output, negative input in the app.",
    "Storage index 3 is used for input power and PV production in the app; "
    "it is not a separately established grid-charging measurement.",
    "Storage rows are not independently verified physical battery counts.",
    "No source measurement timestamps are established for these payloads; "
    "HTTP receipt times do not prove freshness or simultaneous measurements.",
    "No household-load reconstruction, energy balance or SOC aggregation "
    "is performed.",
)
