import argparse
import contextlib
import getpass
import json
import os
import stat
import sys
import warnings
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from .cache import (
    HistoryCache,
    validate_cache_path,
    validate_device_name,
)
from .client import ClientIdentity, ReadOnlyClient
from .app_energy import (
    build_app_energy_report,
    current_day_window,
    parse_energy_day,
    requested_day_window,
)
from .diagnostics import build_telemetry_report
from .dry_run import build_dry_run
from .errors import (
    AuthenticationError,
    BackendError,
    MaxxiError,
    ProtocolError,
    SessionRejectedError,
    TransportError,
    ValidationError,
)
from .ha_reader import (
    HomeAssistantReader,
    read_ha_token_file,
    validate_ha_url,
)
from .history import validate_window
from .importer import import_history
from .load_model import (
    DEFAULT_MAX_GAP_SECONDS,
    DEFAULT_MIN_COVERAGE,
    MAX_GRID_CHARGE_W,
    build_forecast,
    build_profile,
    make_capture,
    validate_forecast_options,
    validate_model_options,
    validate_recording_options,
)
from .planning_inputs import (
    _ha_configuration,
    build_planning_inputs,
    preflight_planning_inputs,
    validate_ha_capabilities,
    validate_input_config,
)
from .private_io import (
    _check_private_dir,
    _resolve,
    read_private_json,
    write_private_json,
)
from .recorder import record_cycles
from .recording_store import RecordingStore, validate_recording_path
from .review import DECISIONS, REASONS, build_review, review_lines
from .session import SessionStore, validate_session_path

_API_URL = "https://api.maxxisun.app:3000"
_DEFAULT_CACHE = "~/.local/share/maxxi-tariff-planner/history.sqlite3"
_DEFAULT_RECORDINGS = (
    "~/.local/share/maxxi-tariff-planner/recordings.sqlite3"
)
_DEFAULT_SESSION = "~/.config/maxxi-tariff-planner/session.json"
_MAX_KEY_FILE_BYTES = 1024
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
_CONSENT_PREFIX = (
    "This command performs LIVE requests to " + _API_URL + ".\n"
    "- LOGIN can trigger a confirmation email and creates a session.\n"
)
_CONSENT_SCOPE_PROBE = (
    "- It reads your account configuration, device list, live/battery\n"
    "  data and private energy history for the selected device.\n"
)
_CONSENT_SCOPE_ENERGY = (
    "- It reads your account configuration, device list, today's app\n"
    "  energy values and recent house/CCU power for the selected device.\n"
)
_CONSENT_RECORD = (
    "This command performs LIVE requests to " + _API_URL + ".\n"
    "- It reuses a confirmed saved session and the stored or explicitly\n"
    "  selected device; no automatic login or confirmation email is requested.\n"
    "- It never prompts for an account email or confirmation code.\n"
    "  A missing or rejected session stops recording.\n"
    "- Each cycle reads GET_USER and DATA today/liveCons/liveCCUPower,\n"
    "  then stores normalized captures in a private local database (0600).\n"
    "- The app identity is read from --api-key-file. The session token\n"
    "  and device choice remain in private local files (0600, not encrypted);\n"
    "  the token is never logged.\n"
    "- Nothing is written to the CCU. Ctrl+C keeps committed captures.\n"
    "--allow-live is your explicit authorization for this run."
)
_CONSENT_PREPARE_INPUTS = (
    "This command performs LIVE requests to " + _API_URL + "\n"
    "and read-only data queries to your Home Assistant instance.\n"
    "- It reuses a confirmed saved session and the stored or explicitly\n"
    "  selected device; no automatic login or confirmation email is requested.\n"
    "- It never prompts for an account email or confirmation code.\n"
    "  A missing or rejected session stops the command.\n"
    "- It reads GET_USER and DATA live/liveBttr once, then queries\n"
    "  Home Assistant GET /api/config, /api/services and the configured\n"
    "  price sensor. A Tibber config additionally POSTs\n"
    "  tibber.get_prices once; an EPEX config reads only the cached\n"
    "  market-price sensor attributes. forecast_solar.get_forecast\n"
    "  is POSTed once per configured PV entry.\n"
    "- The app identity is read from --api-key-file and is never sent\n"
    "  to Home Assistant. The HA token comes from --ha-token-file\n"
    "  and is never logged or sent anywhere else.\n"
    "- No device-control or configuration writes to the CCU or Home\n"
    "  Assistant; no installs or notifications. HA data queries may\n"
    "  return cached integration data.\n"
    "--allow-live is your explicit authorization for this run."
)
_CONSENT_SUFFIX = (
    "- Nothing is written to the CCU; account email and code are\n"
    "  never stored.\n"
    "- With --api-key-file, the static app client identity is read from\n"
    "  a private local file you selected; email and code are entered visibly.\n"
    "  Do not share the code or terminal capture.\n"
    "- By default the confirmed session token and your device choice\n"
    "  are stored locally (0600, not encrypted) so later runs skip\n"
    "  login and selection; use --no-session for memory-only operation.\n"
    "  The token is never logged.\n"
    "--allow-live is your explicit authorization for this run."
)
_SAFE_DEVICE_KEYS = ("type", "model", "firmwareVersion", "timezone", "version")


def _safe_scalar(value) -> str:
    text = str(value)
    escaped = "".join(
        char if 32 <= ord(char) < 127 else f"\\x{ord(char):02x}"
        for char in text
    )
    return escaped[:64]


def _parse_datetime(value: str, name: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        raise ValidationError(f"{name} must be an ISO 8601 datetime.") from None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValidationError(f"{name} must include a timezone offset.")
    return parsed.astimezone(UTC)


def _secret(prompt: str) -> str:
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        try:
            return getpass.getpass(prompt)
        except getpass.GetPassWarning:
            raise ValidationError(
                "Private input requires a terminal."
            ) from None


def _load_api_key_file(path) -> str:
    try:
        requested = Path(path).expanduser()
        if requested.is_symlink():
            raise ValidationError("Unsafe api key file.")
        resolved = requested.resolve()
        if resolved.is_relative_to(_PROJECT_ROOT):
            raise ValidationError("Unsafe api key file.")
        fd = os.open(
            resolved,
            os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0),
        )
        try:
            info = os.fstat(fd)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid()
                or info.st_mode & 0o077
            ):
                raise ValidationError("Unsafe api key file.")
            data = os.read(fd, _MAX_KEY_FILE_BYTES + 1)
        finally:
            os.close(fd)
    except ValidationError:
        raise
    except (OSError, TypeError, ValueError):
        raise ValidationError("Unsafe api key file.") from None
    if len(data) > _MAX_KEY_FILE_BYTES or not data:
        raise ValidationError("Unsafe api key file.")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise ValidationError("Unsafe api key file.") from None
    if text.endswith("\r\n"):
        text = text[:-2]
    elif text.endswith("\n"):
        text = text[:-1]
    try:
        return ClientIdentity(api=text).api
    except ValidationError:
        raise ValidationError("Unsafe api key file.") from None


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="maxxi_tariff_planner",
        description="Read-only MaxxiCharge CCU V2 utility.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    probe = subparsers.add_parser(
        "probe", help="Read device list, config and data availability."
    )
    probe.add_argument(
        "--allow-live", action="store_true", required=True,
        help="Acknowledge that live backend requests will be made.",
    )
    probe.add_argument("--start", required=True,
                       help="ISO 8601 start with timezone offset.")
    probe.add_argument("--end", required=True,
                       help="ISO 8601 end with timezone offset (max 24h).")
    probe.add_argument(
        "--api-key-file", default=None,
        help="Private file with the static app client identity.",
    )
    probe.add_argument(
        "--device", default=None,
        help="Exact device name to select without prompting.",
    )
    probe_session = probe.add_mutually_exclusive_group()
    probe_session.add_argument(
        "--session-file", default=None,
        help="Private session token file (default: "
        + _DEFAULT_SESSION + ").",
    )
    probe_session.add_argument(
        "--no-session", action="store_true",
        help="Do not read or store any session token.",
    )
    probe.add_argument(
        "--show-history", action="store_true",
        help="Additionally print PRIVATE hourly history rows (opt-in).",
    )
    probe.add_argument(
        "--show-telemetry", action="store_true",
        help="Additionally print PRIVATE app-named telemetry (opt-in).",
    )
    energy = subparsers.add_parser(
        "probe-energy",
        help="Read today's app energy and recent house/CCU power.",
    )
    energy.add_argument(
        "--allow-live", action="store_true", required=True,
        help="Acknowledge that live backend requests will be made.",
    )
    energy.add_argument(
        "--api-key-file", default=None,
        help="Private file with the static app client identity.",
    )
    energy.add_argument(
        "--device", default=None,
        help="Exact device name to select without prompting.",
    )
    energy.add_argument(
        "--show-values", action="store_true",
        help="Additionally print PRIVATE normalized values (opt-in).",
    )
    energy.add_argument(
        "--day", default=None,
        help="Experimental: request one past local app day "
        "(YYYY-MM-DD) instead of the current day plus recent power.",
    )
    energy_session = energy.add_mutually_exclusive_group()
    energy_session.add_argument(
        "--session-file", default=None,
        help="Private session token file (default: "
        + _DEFAULT_SESSION + ").",
    )
    energy_session.add_argument(
        "--no-session", action="store_true",
        help="Do not read or store any session token.",
    )
    importer = subparsers.add_parser(
        "import-history", help="Import energy history into a private cache."
    )
    importer.add_argument(
        "--allow-live", action="store_true", required=True,
        help="Acknowledge that live backend requests will be made.",
    )
    importer.add_argument("--start", required=True,
                          help="ISO 8601 start with timezone offset.")
    importer.add_argument("--end", required=True,
                          help="ISO 8601 end with timezone offset (max 31d).")
    importer.add_argument(
        "--cache", default=_DEFAULT_CACHE,
        help="Private cache path outside the repository.",
    )
    importer.add_argument(
        "--ack-unverified-history", action="store_true", required=True,
        help="Acknowledge unverified history units and semantics.",
    )
    importer.add_argument(
        "--api-key-file", default=None,
        help="Private file with the static app client identity.",
    )
    importer.add_argument(
        "--device", default=None,
        help="Exact device name to select without prompting.",
    )
    importer_session = importer.add_mutually_exclusive_group()
    importer_session.add_argument(
        "--session-file", default=None,
        help="Private session token file (default: "
        + _DEFAULT_SESSION + ").",
    )
    importer_session.add_argument(
        "--no-session", action="store_true",
        help="Do not read or store any session token.",
    )
    recorder = subparsers.add_parser(
        "record",
        help="Repeatedly capture app energy/power into a private store.",
    )
    recorder.add_argument(
        "--allow-live", action="store_true", required=True,
        help="Acknowledge that live backend requests will be made.",
    )
    recorder.add_argument(
        "--api-key-file", required=True,
        help="Private file with the static app client identity.",
    )
    recorder.add_argument(
        "--recordings", default=_DEFAULT_RECORDINGS,
        help="Private recording database outside the repository.",
    )
    recorder.add_argument(
        "--session-file", default=None,
        help="Private session token file (default: "
        + _DEFAULT_SESSION + ").",
    )
    recorder.add_argument(
        "--device", default=None,
        help="Exact device name to select without prompting.",
    )
    recorder.add_argument(
        "--samples", type=int, default=120,
        help="Number of capture cycles (1..1440, default 120).",
    )
    recorder.add_argument(
        "--interval", type=float, default=60.0,
        help="Seconds between cycle starts (60..3600, default 60).",
    )

    def offline(name, helptext):
        sub = subparsers.add_parser(name, help=helptext)
        sub.add_argument("--device", required=True,
                         help="Exact device name.")
        sub.add_argument("--start", required=True,
                         help="ISO 8601 start with timezone offset.")
        sub.add_argument("--end", required=True,
                         help="ISO 8601 end with timezone offset.")
        sub.add_argument("--timezone", default="Europe/Berlin",
                         help="IANA timezone (default Europe/Berlin).")
        sub.add_argument("--cache", default=_DEFAULT_CACHE,
                         help="Private history cache path.")
        sub.add_argument(
            "--recordings", default=_DEFAULT_RECORDINGS,
            help="Private recording database path.",
        )
        sub.add_argument("--max-grid-charge-w", type=float, default=None,
                         help="Assumed AC grid-charge power cap in W.")
        sub.add_argument("--max-gap-seconds", type=float, default=None,
                         help="Max capture gap before an interval breaks.")
        sub.add_argument("--min-coverage", type=float, default=None,
                         help="Minimum hourly coverage fraction.")
        sub.add_argument(
            "--json", action="store_true",
            help="Print the PRIVATE normalized result as JSON (opt-in).",
        )
        sub.add_argument(
            "--output", default=None,
            help="Write the PRIVATE normalized JSON to a new file "
            "outside the project (never overwrites).",
        )
        return sub

    offline(
        "profile",
        "Offline: derive an assumed-AC hourly load profile from "
        "recordings and cached history.",
    )
    forecaster = offline(
        "forecast",
        "Offline: build an empirical hourly load forecast from "
        "recordings and cached history.",
    )
    forecaster.add_argument(
        "--at", required=True,
        help="UTC-hour-aligned forecast start (ISO 8601).",
    )
    forecaster.add_argument(
        "--hours", type=int, default=24,
        help="Elapsed forecast hours (1..168, default 24).",
    )
    forecaster.add_argument(
        "--legacy-clock-hour", action="store_true",
        help="Use the legacy clock-hour-only model for comparison.",
    )
    dry = subparsers.add_parser(
        "dry-run",
        help="Offline: simulate a quarter-hour charge/hold heuristic "
        "on a forecast and scenario file.",
    )
    dry.add_argument("--forecast", required=True,
                     help="Private JSON file with a normalized forecast.")
    dry.add_argument("--scenario", required=True,
                     help="Private JSON file with prices, PV and battery "
                     "options.")
    dry.add_argument(
        "--load-basis", choices=("upper", "central"), default="upper",
        help="Forecast load basis (default upper).",
    )
    dry.add_argument(
        "--show-windows", action="store_true",
        help="Show local model windows for manual review; "
        "no device commands.",
    )
    dry.add_argument(
        "--json", action="store_true",
        help="Print the PRIVATE normalized result as JSON (opt-in).",
    )
    dry.add_argument(
        "--output", default=None,
        help="Write the PRIVATE normalized JSON to a new file "
        "outside the project (never overwrites).",
    )
    review = subparsers.add_parser(
        "review",
        help="Offline: record your manual decision for a saved "
        "dry-run report.",
    )
    review.add_argument(
        "--report", required=True,
        help="Private simulated dry-run JSON file.",
    )
    review.add_argument(
        "--decision", required=True, choices=DECISIONS,
    )
    review.add_argument(
        "--reason", action="append", choices=REASONS, default=[],
    )
    review.add_argument(
        "--output", default=None,
        help="New private file (default: review- prefix next to "
        "the report).",
    )
    prepare = subparsers.add_parser(
        "prepare-inputs",
        help="Collect planner inputs from the app session and "
        "Home Assistant data queries.",
    )
    prepare.add_argument(
        "--allow-live", action="store_true", required=True,
        help="Acknowledge that live backend and HA requests will "
        "be made.",
    )
    prepare.add_argument(
        "--api-key-file", required=True,
        help="Private file with the static app client identity.",
    )
    prepare.add_argument(
        "--ha-token-file", required=True,
        help="Private 0600 file with a Home Assistant long-lived "
        "access token.",
    )
    prepare.add_argument(
        "--config", required=True,
        help="Private JSON planner input configuration.",
    )
    prepare.add_argument(
        "--forecast", required=True,
        help="Private JSON normalized household load forecast.",
    )
    prepare.add_argument(
        "--daily-draft", action="store_true",
        help="Read-only EPEX inputs through the end of tomorrow (Europe/Berlin).",
    )
    prepare.add_argument(
        "--device", default=None,
        help="Exact device name to select without prompting.",
    )
    prepare.add_argument(
        "--session-file", default=None,
        help="Private session token file (default: "
        + _DEFAULT_SESSION + ").",
    )
    prepare.add_argument(
        "--json", action="store_true",
        help="Print the PRIVATE normalized result as JSON (opt-in).",
    )
    prepare.add_argument(
        "--output", default=None,
        help="Write the PRIVATE normalized JSON to a new file "
        "outside the project (never overwrites).",
    )
    return parser


def _consent(command: str = "probe", *, file=None) -> None:
    target = file if file is not None else sys.stdout
    if command == "record":
        print(_CONSENT_RECORD, file=target)
        return
    if command == "prepare-inputs":
        print(_CONSENT_PREPARE_INPUTS, file=target)
        return
    scope = {
        "probe-energy": _CONSENT_SCOPE_ENERGY,
    }.get(command, _CONSENT_SCOPE_PROBE)
    print(_CONSENT_PREFIX + scope + _CONSENT_SUFFIX, file=target)


def _identity(api_key_file) -> ClientIdentity:
    if api_key_file is not None:
        return ClientIdentity(api=_load_api_key_file(api_key_file))
    return ClientIdentity(api=_secret("Client identity (api): "))


def _session(
    transport,
    identity,
    session_store=None,
    device_name=None,
    interactive=True,
    quiet=False,
):
    client = ReadOnlyClient(
        identity,
        transport=transport,
        on_session_token=(
            session_store.save if session_store is not None else None
        ),
    )
    user = None
    if session_store is not None:
        saved = session_store.load()
        if saved is not None:
            try:
                user = client.resume_session(saved)
                if not quiet:
                    print("Existing session resumed; no login required.")
            except SessionRejectedError:
                if not interactive:
                    raise
                print(
                    "The saved session was rejected; a fresh login is "
                    "required."
                )
    if user is None:
        if not interactive:
            raise AuthenticationError(
                "A confirmed saved session is required for this "
                "command."
            )
        email = input("Account email (visible): ")
        client.login(email)
        code = input("Confirmation code (visible): ")
        client.confirm(code)
        user = client.get_user()
    devices = user.get("devices")
    if not devices:
        raise ValidationError("The account contains no devices.")
    names = [device["name"] for device in devices]
    if device_name is not None:
        if device_name not in names:
            raise ValidationError(
                "The requested device is not on this account."
            )
        chosen, source = device_name, "requested"
    else:
        remembered = (
            session_store.device_name
            if session_store is not None
            else None
        )
        if remembered is not None:
            if remembered not in names:
                raise ValidationError(
                    "The remembered device is not on this account."
                )
            chosen, source = remembered, "remembered"
        elif len(names) == 1:
            chosen, source = names[0], "only"
        else:
            if not interactive:
                raise AuthenticationError(
                    "An unambiguous device is required for this "
                    "command; pass --device or store a selection."
                )
            print("Devices on this account:")
            for device in devices:
                print(f"  - {_safe_scalar(device['name'])}")
            chosen = input("Select device name: ").strip()
            source = "selected"
    device = client.select_device(chosen)
    if session_store is not None:
        session_store.remember_device(device["name"])
    if not quiet:
        print(
            f"Device {source}: {_safe_scalar(device['name'])}"
        )
    return client, device


def _history_value(value) -> str:
    return str(value) if value is not None else "unknown"


def _probe(
    client, device, start, end, show_history, show_telemetry=False
) -> int:
    live = client.get_live_data(device["name"])
    battery = client.get_battery_data(device["name"])
    history = client.get_history(device["name"], start, end)
    print(f"Selected device: {_safe_scalar(device['name'])}")
    for key in _SAFE_DEVICE_KEYS:
        value = device.get(key)
        if type(value) in (str, int, float, bool):
            print(f"  {key}: {_safe_scalar(value)}")
    print(
        f"Live data: {len(live.values)} values (app role mapping "
        "available; physical semantics unverified)."
    )
    if isinstance(battery.data, list):
        print(f"Battery data: array with {len(battery.data)} entries.")
    elif isinstance(battery.data, dict):
        print(f"Battery data: object with {len(battery.data)} fields.")
    else:
        print("Battery data: unavailable structure.")
    print(
        f"History: {len(history.records)} hourly records within "
        f"[{history.start.isoformat()}, {history.end.isoformat()})."
    )
    print(
        "History unit/semantics are UNVERIFIED and not a confirmed "
        "household-consumption series."
    )
    if show_history:
        print(
            "PRIVATE energy history rows follow; do not share this output."
        )
        print(
            "timestamp,batteryConsumption,pvGeneration,"
            "gridConsumption,gridFeedIn"
        )
        for record in history.records:
            print(
                ",".join(
                    (
                        record.timestamp.isoformat(),
                        _history_value(record.battery_consumption),
                        _history_value(record.pv_generation),
                        _history_value(record.grid_consumption),
                        _history_value(record.grid_feed_in),
                    )
                )
            )
    if show_telemetry:
        print(
            "PRIVATE app telemetry follows; values use app display "
            "names only and are physically unverified. Do not share "
            "this output."
        )
        print("BEGIN PRIVATE APP TELEMETRY")
        print(
            json.dumps(
                build_telemetry_report(live, battery),
                indent=2,
                allow_nan=False,
            )
        )
        print("END PRIVATE APP TELEMETRY")
    return 0


def _import(client, device, start, end, cache_path) -> int:
    print(
        "History units and semantics are UNVERIFIED "
        "('app_kwh_unverified'); records are stored without physical "
        "claims and no household-consumption series is reconstructed."
    )
    with HistoryCache(cache_path) as cache:
        result = import_history(client, cache, device["name"], start, end)
    print(f"Requested windows: {result.requested_windows}")
    print(f"Submitted records: {result.imported_records}")
    print(f"Cached records in range: {result.cache_records}")
    return 0


def _probe_energy(client, device, show_values, day=None) -> int:
    timezone = device.get("timezone")
    if day is None:
        start, end = current_day_window(timezone)
        calls = (
            ("today", lambda: client.get_today_data(
                device["name"], start, end)),
            ("liveCons", lambda: client.get_live_consumption_data(
                device["name"])),
            ("liveCCUPower", lambda: client.get_live_ccu_power_data(
                device["name"])),
        )
    else:
        start, end = requested_day_window(timezone, day)
        calls = (
            ("today", lambda: client.get_today_data(
                device["name"], start, end)),
        )
    results = {}
    errors = {}
    for request_type, call in calls:
        try:
            results[request_type] = call()
        except (BackendError, ProtocolError, TransportError) as exc:
            errors[request_type] = exc
    report = build_app_energy_report(
        results, errors, daily_only=day is not None
    )
    if day is None:
        print(
            "App-reported energy/power (app_reported values, not a "
            "reconstructed household load):"
        )
    else:
        print(
            "App-reported energy for the requested day "
            "(experimental requested app day; period support and "
            "completeness not yet established; app_reported values, "
            "not a reconstructed household load):"
        )
    for request_type, source in report["sources"].items():
        if "point_count" in source:
            detail = f" ({source['point_count']} samples)"
        elif "fields" in source:
            detail = f" ({len(source['fields'])} fields)"
        elif "error" in source:
            detail = f" ({source['error']['kind']})"
        else:
            detail = ""
        print(f"  {request_type}: {source['status']}{detail}")
    if show_values:
        print(
            "PRIVATE app energy values follow; app-reported and "
            "physically unverified. Do not share this output."
        )
        print("BEGIN PRIVATE APP ENERGY")
        print(
            json.dumps(report, indent=2, allow_nan=False)
        )
        print("END PRIVATE APP ENERGY")
    return 1 if errors else 0


def _energy_sources(client, device):
    start, end = current_day_window(device.get("timezone"))
    calls = (
        ("today", lambda: client.get_today_data(
            device["name"], start, end)),
        ("liveCons", lambda: client.get_live_consumption_data(
            device["name"])),
        ("liveCCUPower", lambda: client.get_live_ccu_power_data(
            device["name"])),
    )
    results = {}
    errors = {}
    for request_type, call in calls:
        try:
            results[request_type] = call()
        except (BackendError, ProtocolError, TransportError) as exc:
            errors[request_type] = exc
    return results, errors


def _record(args, transport) -> int:
    validate_recording_options(args.samples, args.interval)
    recordings_path = validate_recording_path(args.recordings)
    session_path = validate_session_path(
        args.session_file or _DEFAULT_SESSION
    )
    if args.device is not None:
        validate_device_name(args.device)
    _consent("record")
    identity = _identity(args.api_key_file)
    pinned = args.device

    def capture_once():
        nonlocal pinned
        with SessionStore(session_path, identity) as store:
            client, device = _session(
                transport,
                identity,
                store,
                args.device,
                interactive=False,
                quiet=True,
            )
            if pinned is None:
                pinned = device["name"]
            elif device["name"] != pinned:
                raise ValidationError(
                    "The selected device changed during recording."
                )
            timezone = device.get("timezone")
            results, errors = _energy_sources(client, device)
            return make_capture(
                device["name"],
                timezone,
                results,
                errors,
                captured_at=datetime.now(UTC),
            )

    with RecordingStore(recordings_path) as store:
        summary = record_cycles(
            capture_once,
            store,
            samples=args.samples,
            interval_seconds=args.interval,
        )
    print(
        f"Recording complete: {summary['cycles']} cycles stored, "
        f"{summary['source_failures']} unavailable source reads."
    )
    return 0 if summary["source_failures"] == 0 else 1


def _preflight_output_path(value) -> None:
    resolved = _resolve(value)
    if resolved.is_relative_to(_PROJECT_ROOT) or resolved.exists():
        raise ValidationError("Unsafe private JSON file.")
    parent = resolved.parent
    if not parent.exists():
        raise ValidationError("Unsafe private JSON file.")
    _check_private_dir(parent)


def _prepare_inputs(args, transport, ha_reader_factory, *, native_ha_reader=None) -> int:
    config = validate_input_config(read_private_json(args.config))
    forecast = read_private_json(args.forecast)
    preflight = preflight_planning_inputs(
        forecast, config, now=datetime.now(UTC), daily_draft=args.daily_draft,
    )
    start = _parse_datetime(preflight["start"], "forecast start")
    end = _parse_datetime(preflight["end"], "forecast end")
    ha_url = validate_ha_url(
        config["ha_url"], allow_http=config["allow_http"]
    )
    if args.device is not None:
        validate_device_name(args.device)
    session_path = validate_session_path(
        args.session_file or _DEFAULT_SESSION
    )
    if args.output is not None:
        _preflight_output_path(args.output)
    if preflight.get("deferred_reason") is not None:
        _status(args, "Planner inputs status: insufficient_data")
        _status(
            args,
            "Next-day draft attempts run 15:15 to before 23:00 Europe/Berlin."
            if args.daily_draft else "EPEX planning deferred until after 15:00 Europe/Berlin.",
        )
        _status(args, "Device commands generated: False")
        _emit_private(preflight, args)
        return 1
    _consent(
        "prepare-inputs",
        file=sys.stderr if args.json else None,
    )
    identity = _identity(args.api_key_file)
    ha_token = (
        read_ha_token_file(args.ha_token_file)
        if native_ha_reader is None else None
    )
    with SessionStore(session_path, identity) as store:
        client, device = _session(
            transport,
            identity,
            store,
            args.device,
            interactive=False,
            quiet=True,
        )
        device_received_at = datetime.now(UTC)
        live = client.get_live_data(device["name"])
        storage = client.get_battery_data(device["name"])
    factory = (
        HomeAssistantReader
        if ha_reader_factory is None
        else ha_reader_factory
    )
    reader = (
        native_ha_reader
        if native_ha_reader is not None
        else factory(ha_url, ha_token, allow_http=config["allow_http"])
    )
    ha_config = reader.configuration()
    provider = config.get("price_provider", "tibber")
    if native_ha_reader is None:
        validate_ha_capabilities(
            ha_config, reader.services(), price_provider=provider
        )
    else:
        _ha_configuration(ha_config)
        reader.require_actions(needs_tibber=provider == "tibber")
    price_state = reader.price_state(config["price_entity_id"])
    price_response = (
        reader.tibber_prices(start, end)
        if provider == "tibber"
        else None
    )
    if config["version"] == 1:
        entries = [config["forecast_solar_entry"]]
    else:
        entries = list(config["forecast_solar_entries"])
    pv_responses = {
        entry: reader.solar_forecast(entry, start, end)
        for entry in entries
    }
    pv_response = (
        pv_responses[entries[0]]
        if config["version"] == 1
        else pv_responses
    )
    result = build_planning_inputs(
        forecast,
        config,
        ha_config,
        price_state,
        price_response,
        pv_response,
        live,
        storage,
        now=datetime.now(UTC),
        device_config=device,
        device_received_at=device_received_at,
        daily_draft=args.daily_draft,
    )
    _status(args, f"Planner inputs status: {result['status']}")
    _status(
        args,
        f"Known quarters: price {result['known_price_quarters']}, "
        f"pv {result['known_pv_quarters']}",
    )
    if result["status"] != "ready":
        _status(
            args,
            f"Missing quarters: {len(result['missing_quarters'])}",
        )
    _status(
        args,
        f"Device commands generated: "
        f"{result['device_commands_generated']}",
    )
    _emit_private(result, args)
    return 0 if result["status"] == "ready" else 1


def _status(args, message) -> None:
    print(message, file=sys.stderr if args.json else sys.stdout)


def _emit_private(document, args) -> None:
    if getattr(args, "output", None) is not None:
        write_private_json(args.output, document)
        _status(args, "Private JSON written to a new file.")
    if getattr(args, "json", False):
        print(
            "PRIVATE normalized result on stdout; do not share it.",
            file=sys.stderr,
        )
        print(json.dumps(document, indent=2, allow_nan=False))


def _existing_recording_path(value) -> Path | None:
    path = validate_recording_path(value)
    return path if path.exists() else None


def _existing_cache_path(value) -> Path | None:
    path = validate_cache_path(value)
    return path if path.exists() else None


def _profile_result(args):
    start = _parse_datetime(args.start, "--start")
    end = _parse_datetime(args.end, "--end")
    start, end = validate_window(start, end, max_span=timedelta(days=31))
    device = validate_device_name(args.device)
    try:
        ZoneInfo(args.timezone)
    except Exception:
        raise ValidationError(
            "--timezone must be a valid IANA timezone."
        ) from None
    max_grid = (
        MAX_GRID_CHARGE_W
        if args.max_grid_charge_w is None
        else args.max_grid_charge_w
    )
    max_gap = (
        DEFAULT_MAX_GAP_SECONDS
        if args.max_gap_seconds is None
        else args.max_gap_seconds
    )
    min_cov = (
        DEFAULT_MIN_COVERAGE
        if args.min_coverage is None
        else args.min_coverage
    )
    validate_model_options(max_grid, max_gap, min_cov)
    recordings_path = _existing_recording_path(args.recordings)
    cache_path = _existing_cache_path(args.cache)
    absent = []
    if recordings_path is None:
        absent.append("recordings")
        captures = ()
    else:
        with RecordingStore(recordings_path, readonly=True) as store:
            captures = store.get_captures(device, start, end)
    if cache_path is None:
        absent.append("history cache")
        records = ()
    else:
        with HistoryCache(cache_path) as cache:
            records = cache.get_records(device, start, end)
    profile = build_profile(
        records,
        captures,
        start=start,
        end=end,
        timezone_name=args.timezone,
        max_grid_charge_w=max_grid,
        max_gap_seconds=max_gap,
        min_coverage=min_cov,
    )
    return profile, len(records), len(captures), absent


def _offline(args) -> int:
    if args.command == "dry-run":
        forecast = read_private_json(args.forecast)
        scenario = read_private_json(args.scenario)
        result = build_dry_run(
            forecast, scenario, load_basis=args.load_basis
        )
        _status(args, f"Dry run status: {result['status']}")
        if result.get("reason"):
            _status(args, f"Dry run reason: {result['reason']}")
        proposal = result.get("proposal")
        if proposal is not None:
            _status(args, f"Proposal: {proposal}")
        _status(
            args,
            f"Device commands generated: "
            f"{result['device_commands_generated']}",
        )
        _status(
            args,
            "Heuristic output is not an optimized or validated plan.",
        )
        if result.get("price_basis") == "net_wholesale":
            _status(
                args,
                "Net wholesale model only; costs and differences "
                "are not billed prices or savings.",
            )
        elif result.get("price_basis") == "epex_total_price":
            _status(
                args,
                "EPEX Total Price tariff estimate; costs and differences "
                "are not billed prices or savings.",
            )
        if result.get("battery_state_source") == "app_reported_storage":
            _status(
                args,
                "App-reported battery capacity and energy are model assumptions, "
                "not verified usable values.",
            )
        if result.get("pv_night_zero_modeled") is True:
            _status(
                args,
                "Nighttime PV zeros are model-derived; missing forecasts outside "
                "the enabled model windows still block simulation.",
            )
        if result.get("pv_site_shading_zero_modeled") is True:
            _status(
                args,
                "Site-shading PV zeros near sunrise or sunset are assumptions, "
                "not provider forecasts or measurements.",
            )
        if result.get("status") == "simulated":
            _status(
                args,
                "Baseline: no additional grid charging; not your saved "
                "CCU schedule.",
            )
            comparison = result["manual_schedule_comparison"]
            detail = (
                ""
                if comparison["reason"] is None
                else " (" + comparison["reason"] + ")"
            )
            _status(
                args,
                "Saved CCU schedule comparison: "
                + comparison["status"]
                + detail,
            )
        if args.show_windows and result["status"] == "simulated":
            for line in review_lines(
                result, forecast.get("timezone")
            ):
                _status(args, line)
        _emit_private(result, args)
        return 0
    at = None
    if args.command == "forecast":
        at = validate_forecast_options(
            _parse_datetime(args.at, "--at"), args.hours
        )
        if _parse_datetime(args.end, "--end") > at:
            raise ValidationError(
                "Forecast training must end no later than "
                "prediction start."
            )
    profile, record_count, capture_count, absent = _profile_result(args)
    for name in absent:
        _status(args, f"Input source absent (not created): {name}")
    _status(args, f"History records loaded: {record_count}")
    _status(args, f"Capture headers loaded: {capture_count}")
    if args.command == "profile":
        _status(args, f"Profile status: {profile['status']}")
        _status(
            args,
            f"Training-eligible hours: "
            f"{sum(1 for row in profile['hourly_estimates'] if row['training_eligible'])}",
        )
        _emit_private(profile, args)
        return 0
    forecast = build_forecast(
        profile,
        at=at,
        hours=args.hours,
        calendar_aware=not args.legacy_clock_hour,
    )
    _status(args, f"Forecast status: {forecast['status']}")
    _status(args, f"Forecast slots: {len(forecast['slots'])}")
    for method, count in forecast.get(
        "slot_method_counts", {}
    ).items():
        _status(args, f"  {method}: {count}")
    if forecast.get("reason"):
        _status(args, f"Forecast reason: {forecast['reason']}")
    _emit_private(forecast, args)
    return 0


def _run(args, transport, ha_reader_factory=None) -> int:
    if args.command == "review":
        source = Path(args.report).expanduser()
        review = build_review(
            read_private_json(source),
            decision=args.decision,
            reasons=args.reason,
        )
        output = args.output or source.with_name(
            "review-" + source.name
        )
        write_private_json(output, review)
        print("Private manual review written to a new file.")
        return 0
    if args.command in ("profile", "forecast", "dry-run"):
        return _offline(args)
    if args.command == "record":
        return _record(args, transport)
    if args.command == "prepare-inputs":
        return _prepare_inputs(args, transport, ha_reader_factory)
    if args.command == "probe-energy":
        if args.day is not None:
            parse_energy_day(args.day)
        start = end = None
        cache_path = None
    else:
        start = _parse_datetime(args.start, "--start")
        end = _parse_datetime(args.end, "--end")
    if args.command == "probe-energy":
        pass
    elif args.command == "probe":
        start, end = validate_window(
            start, end, max_span=timedelta(hours=24)
        )
        cache_path = None
    elif args.command == "import-history":
        start, end = validate_window(
            start, end, max_span=timedelta(days=31)
        )
        cache_path = validate_cache_path(args.cache)
    if args.device is not None:
        validate_device_name(args.device)
    session_path = None
    if not args.no_session:
        session_path = validate_session_path(
            args.session_file or _DEFAULT_SESSION
        )
    _consent(args.command)
    identity = _identity(args.api_key_file)
    store_context = (
        SessionStore(session_path, identity)
        if session_path is not None
        else contextlib.nullcontext(None)
    )
    with store_context as store:
        client, device = _session(
            transport, identity, store, args.device
        )
        if args.command == "probe-energy":
            return _probe_energy(
                client, device, args.show_values, day=args.day
            )
        if args.command == "probe":
            return _probe(
                client,
                device,
                start,
                end,
                args.show_history,
                args.show_telemetry,
            )
        return _import(client, device, start, end, cache_path)


def main(argv=None, *, transport=None, ha_reader_factory=None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        return _run(args, transport, ha_reader_factory)
    except (KeyboardInterrupt, EOFError):
        print("\nAborted.", file=sys.stderr)
        return 130
    except MaxxiError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(
            f"Unexpected {type(exc).__name__}; details withheld.",
            file=sys.stderr,
        )
        return 2
