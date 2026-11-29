"""Quarter-hour, inventory-constrained heuristic; no device command generation."""

from __future__ import annotations

import math
import re
from datetime import time, timedelta
from zoneinfo import ZoneInfo

from .errors import ValidationError
from .load_model import MAX_GRID_CHARGE_W, _number, _utc
from .manual_schedule import MODES, REFERENCE_SOURCE, UNAVAILABLE_REASONS, reference_modes

_BATTERY_KEYS = (
    "usable_capacity_kwh", "initial_energy_kwh", "reserve_kwh",
    "charge_efficiency", "discharge_efficiency",
    "max_discharge_w", "max_battery_charge_w",
)
_ENERGY_BASIS = "pv_ac_equivalent_battery_usable_dc"
_QUARTER = timedelta(minutes=15)
_WINDOW_COST_EUR = 0.001
_ENERGY_EPSILON = 1e-9
DEFAULT_END_SOC_TARGET_PERCENT = 10.0
DEFAULT_NO_HOLD_PERIODS = ("06:30-09:30", "12:00-14:00", "19:30-21:00")
_PERIOD = re.compile(r"((?:[01][0-9]|2[0-3]):(?:00|15|30|45))-"
                     r"((?:[01][0-9]|2[0-3]):(?:00|15|30|45)|24:00)")


def validate_no_hold_periods(periods):
    if not isinstance(periods, (list, tuple)) or len(periods) > 96:
        raise ValidationError("No-hold periods must be a list of local HH:MM-HH:MM windows.")
    for window in periods:
        match = _PERIOD.fullmatch(window) if type(window) is str else None
        if match is None or match[1] >= match[2]:
            raise ValidationError("No-hold periods need increasing quarter-hour boundaries.")
    result = sorted(periods)
    if any(left[6:] > right[:5] for left, right in zip(result, result[1:])):
        raise ValidationError("No-hold periods must not overlap.")
    return result


def _positive(value, *, maximum=None):
    value = _number(value, minimum=0, maximum=maximum)
    if value <= 0:
        raise ValidationError("A strictly positive scenario value is required.")
    return value


def _quarter_aligned(instant):
    return not (instant.minute % 15 or instant.second or instant.microsecond)


def _scenario(scenario):
    if (
        type(scenario) is not dict
        or set(scenario) - {
            "version", "currency", "price_unit", "energy_basis",
            "max_grid_charge_w", "slots", *_BATTERY_KEYS,
        }
        or type(scenario.get("version")) is not int
        or scenario["version"] != 1
        or scenario.get("currency") != "EUR"
        or scenario.get("price_unit") != "EUR/kWh"
        or scenario.get("energy_basis") != _ENERGY_BASIS
        or not all(key in scenario for key in _BATTERY_KEYS)
    ):
        raise ValidationError("A versioned EUR/kWh battery/PV scenario is required.")
    options = {
        "usable_capacity_kwh": _positive(scenario["usable_capacity_kwh"]),
        "initial_energy_kwh": _number(scenario["initial_energy_kwh"], minimum=0),
        "reserve_kwh": _number(scenario["reserve_kwh"], minimum=0),
        "charge_efficiency": _positive(scenario["charge_efficiency"], maximum=1),
        "discharge_efficiency": _positive(scenario["discharge_efficiency"], maximum=1),
        "max_discharge_w": _positive(scenario["max_discharge_w"]),
        "max_battery_charge_w": _positive(scenario["max_battery_charge_w"]),
        "max_grid_charge_w": _number(
            scenario.get("max_grid_charge_w", MAX_GRID_CHARGE_W),
            minimum=0, maximum=MAX_GRID_CHARGE_W,
        ),
    }
    if not (
        options["initial_energy_kwh"] <= options["usable_capacity_kwh"]
        and options["reserve_kwh"] <= options["usable_capacity_kwh"]
    ):
        raise ValidationError("Initial energy and reserve must each be within capacity.")
    slots = scenario.get("slots")
    if type(slots) is not list or not 1 <= len(slots) <= 672:
        raise ValidationError("Scenario requires 1 to 672 contiguous tariff slots.")
    parsed = []
    previous_end = None
    for row in slots:
        if type(row) is not dict or set(row) != {
            "start", "end", "price_eur_per_kwh", "pv_kwh"
        }:
            raise ValidationError("Every tariff slot requires explicit price and PV energy.")
        start, end = _utc(row["start"]), _utc(row["end"])
        duration = end - start
        if (
            not _quarter_aligned(start) or not _quarter_aligned(end)
            or duration <= timedelta(0) or duration > timedelta(hours=1)
            or duration % _QUARTER
            or (previous_end is not None and start != previous_end)
        ):
            raise ValidationError("Tariff slots must be contiguous aligned quarter-hour multiples.")
        parsed.append({
            "start": start,
            "end": end,
            "price_eur_per_kwh": _number(row["price_eur_per_kwh"]),
            "pv_kwh": _number(row["pv_kwh"], minimum=0),
        })
        previous_end = end
    return options, parsed


def _forecast_slots(forecast, basis):
    slots = forecast.get("slots")
    if type(slots) is not list or not 1 <= len(slots) <= 168:
        raise ValidationError("A complete normalized hourly forecast is required.")
    parsed = []
    previous_end = None
    for row in slots:
        try:
            start, end = _utc(row["start"]), _utc(row["end"])
            lower = _number(row["lower_kwh"], minimum=0)
            central = _number(row["central_kwh"], minimum=0)
            upper = _number(row["upper_kwh"], minimum=0)
        except (KeyError, TypeError):
            raise ValidationError("Invalid hourly forecast slot.") from None
        if (
            start.minute or start.second or start.microsecond
            or end - start != timedelta(hours=1)
            or (previous_end is not None and start != previous_end)
            or not lower <= central <= upper
        ):
            raise ValidationError("Forecast slots must be ordered complete UTC hours.")
        parsed.append((start, end, central if basis == "central" else upper))
        previous_end = end
    if (
        _utc(forecast.get("start")) != parsed[0][0]
        or _utc(forecast.get("end")) != parsed[-1][1]
    ):
        raise ValidationError("Forecast horizon does not match its slots.")
    return parsed


def _expand(tariffs, forecasts):
    if tariffs[0]["start"] != forecasts[0][0] or tariffs[-1]["end"] != forecasts[-1][1]:
        raise ValidationError("Prices/PV must cover the complete forecast horizon exactly.")
    result = []
    hour_index = 0
    for source_index, tariff in enumerate(tariffs):
        count = (tariff["end"] - tariff["start"]) // _QUARTER
        for part in range(count):
            start = tariff["start"] + part * _QUARTER
            end = start + _QUARTER
            while forecasts[hour_index][1] <= start:
                hour_index += 1
            before, after, hourly = forecasts[hour_index]
            if not before <= start < end <= after:
                raise ValidationError("Tariff allocation does not fit the hourly forecast.")
            result.append({
                "start": start.isoformat(),
                "end": end.isoformat(),
                "tariff_index": source_index,
                "price_eur_per_kwh": tariff["price_eur_per_kwh"],
                "pv_kwh": tariff["pv_kwh"] / count,
                "load_kwh": hourly / 4,
            })
    return result


def _future_need(rows, index, threshold, discharge_efficiency):
    loads = []
    purchase_price = rows[index]["price_eur_per_kwh"]
    for row in rows[index + 1:]:
        if row["price_eur_per_kwh"] < purchase_price:
            break
        if row["price_eur_per_kwh"] > threshold:
            loads.append(max(0.0, row["load_kwh"] - row["pv_kwh"]))
    return math.fsum(loads) / discharge_efficiency


def _limits(options):
    return (
        options["usable_capacity_kwh"], options["reserve_kwh"],
        options["charge_efficiency"], options["discharge_efficiency"],
        options["max_battery_charge_w"] / 4000,
        options["max_discharge_w"] / 4000,
        options["max_grid_charge_w"] / 4000,
    )


def _available_energy(soc, net_load, surplus, limits):
    capacity, reserve, eta_in, eta_out, dc_limit, ac_limit, grid_limit = limits
    pv_charge = max(0.0, min(surplus * eta_in, capacity - soc, dc_limit))
    after_pv = soc + pv_charge
    grid_charge = max(0.0, min(grid_limit, (capacity - after_pv) / eta_in,
                              (dc_limit - pv_charge) / eta_in))
    discharge = max(0.0, min(net_load, (after_pv - reserve) * eta_out, ac_limit))
    return pv_charge, grid_charge, discharge


def _simulate(rows, options, *, propose, forced_modes=None, protected=frozenset()):
    if forced_modes is not None and (
        propose or type(forced_modes) is not list or len(forced_modes) != len(rows)
        or any(type(mode) is not str or mode not in MODES for mode in forced_modes)
    ):
        raise ValidationError("A separate complete saved-reference mode list is required.")
    limits = _limits(options)
    capacity, reserve, eta_in, eta_out, *_ = limits
    soc = options["initial_energy_kwh"]
    schedule = []
    for index, row in enumerate(rows):
        forced = forced_modes[index] if forced_modes is not None else (
            "self_consumption" if index in protected else None
        )
        before = soc
        price = row["price_eur_per_kwh"]
        direct_pv = min(row["load_kwh"], row["pv_kwh"])
        net_load = row["load_kwh"] - direct_pv
        surplus = row["pv_kwh"] - direct_pv
        pv_charge_dc, available_charge, possible = _available_energy(soc, net_load, surplus, limits)
        soc += pv_charge_dc
        hold_target = reserve
        charge_target = reserve
        if propose and forced is None:
            hold_target = min(
                capacity, reserve + _future_need(rows, index, price, eta_out)
            )
            charge_target = (
                capacity if price < 0
                else min(
                    capacity,
                    reserve + _future_need(rows, index, price / (eta_in * eta_out), eta_out),
                )
            )
        grid_charge = 0.0
        if forced == "charge" or (propose and forced is None and soc < charge_target):
            # A charge action is a full 15-minute mode, not an invented setpoint.
            grid_charge = available_charge
        discharge = 0.0
        if forced in ("charge", "hold"):
            mode = forced
            soc += grid_charge * eta_in
        elif grid_charge > 0:
            mode = "charge"
            soc += grid_charge * eta_in
        elif forced != "self_consumption" and price <= 0:
            mode = "hold"
        else:
            if propose and forced is None and soc - possible / eta_out < hold_target:
                mode = "hold"
            else:
                mode = "self_consumption"
                discharge = possible
                soc -= discharge / eta_out
        household_grid = net_load - discharge
        total_grid = household_grid + grid_charge
        schedule.append({
            **row,
            "mode": mode,
            "battery_start_kwh": before,
            "battery_end_kwh": soc,
            "pv_direct_kwh": direct_pv,
            "pv_charge_dc_kwh": pv_charge_dc,
            "pv_curtailed_kwh": max(0.0, surplus - pv_charge_dc / eta_in),
            "battery_discharge_ac_kwh": discharge,
            "grid_household_kwh": household_grid,
            "grid_charge_kwh": grid_charge,
            "grid_import_kwh": total_grid,
            "cost_eur": total_grid * price,
        })
    totals = {
        key: math.fsum(row[key] for row in schedule)
        for key in (
            "load_kwh", "pv_kwh", "pv_direct_kwh", "pv_charge_dc_kwh",
            "pv_curtailed_kwh", "battery_discharge_ac_kwh",
            "grid_household_kwh", "grid_charge_kwh", "grid_import_kwh", "cost_eur",
        )
    }
    totals["ending_battery_kwh"] = soc
    return {"slots": schedule, "totals": totals}


def _whole_day_candidate(rows, options, legacy, *, minimum_ending=None, protected=frozenset()):
    """Search with exact transitions and prune equivalent mode/energy buckets."""
    limits = _limits(options)
    capacity, _, eta_in, eta_out, *_ = limits
    # Cap search size even for very large configured batteries.
    width = max(0.01, capacity / 512)
    states = [(0.0, 0.0, options["initial_energy_kwh"], "self_consumption", None)]
    for index, row in enumerate(rows):
        best = {}
        price = row["price_eur_per_kwh"]
        net_load = max(0.0, row["load_kwh"] - row["pv_kwh"])
        surplus = max(0.0, row["pv_kwh"] - row["load_kwh"])
        for cost, penalty, soc, previous, history in states:
            pv, charge, discharge = _available_energy(soc, net_load, surplus, limits)
            after_pv = soc + pv
            actions = [("self_consumption", after_pv - discharge / eta_out, net_load - discharge)]
            if index not in protected:
                if discharge > _ENERGY_EPSILON or previous == "hold":
                    actions.append(("hold", after_pv, net_load))
                if charge > _ENERGY_EPSILON or previous == "charge":
                    actions.append(("charge", after_pv + charge * eta_in, net_load + charge))
            for mode, ending, grid in actions:
                new_cost = cost + grid * price
                new_penalty = penalty + (_WINDOW_COST_EUR if mode != "self_consumption"
                                         and mode != previous else 0)
                key = (round(ending / width), mode)
                rank = (new_cost + new_penalty, new_cost, -ending)
                if key not in best or rank < best[key][0]:
                    best[key] = (rank, (new_cost, new_penalty, ending, mode, (mode, history)))
        states = [state for _, state in best.values()]
    old = None if legacy is None else legacy["totals"]
    floor = old["ending_battery_kwh"] if minimum_ending is None else minimum_ending
    ceiling = math.inf if old is None else old["cost_eur"]
    eligible = [
        state for state in states
        if state[2] + _ENERGY_EPSILON >= floor
        and state[0] <= ceiling + _ENERGY_EPSILON
    ]
    if not eligible:
        return None
    _, _, _, _, history = min(eligible, key=lambda state: (state[0] + state[1], state[0], -state[2]))
    modes = []
    while history is not None:
        mode, history = history
        modes.append(mode)
    candidate = _simulate(rows, options, propose=False, forced_modes=modes[::-1])
    new = candidate["totals"]
    if (new["cost_eur"] > ceiling + _ENERGY_EPSILON
            or new["ending_battery_kwh"] + _ENERGY_EPSILON < floor):
        return None

    def score(result):
        modes = ["self_consumption"] + [slot["mode"] for slot in result["slots"]]
        windows = sum(mode != "self_consumption" and mode != previous
                      for previous, mode in zip(modes, modes[1:]))
        return result["totals"]["cost_eur"] + windows * _WINDOW_COST_EUR

    return candidate if legacy is None or score(candidate) < score(legacy) - _ENERGY_EPSILON else None


def _manual_comparison(reference, rows, options, chosen, candidate, price_basis):
    comparison = {
        "status": "unavailable", "reason": "not_captured",
        "reference_source": REFERENCE_SOURCE, "slots": [], "totals": None,
        "price_basis": price_basis, "retail_savings_verified": False,
        "existing_schedule_changed": False, "physical_execution_verified": False,
        "notes": [
            "Saved time windows are a frozen configuration snapshot, not observed execution.",
            "All strategies use identical frozen prices, load, PV and battery assumptions.",
            "Positive cost differences mean the generated/selected model costs more than the saved plan.",
            "Terminal battery energy is reported separately and has no monetary credit.",
            "This does not verify Tibber billed prices or prove either strategy optimal.",
        ],
    }
    if type(reference) is dict and reference.get("status") == "unavailable":
        reason = reference.get("reason")
        comparison["reason"] = reason if type(reason) is str and reason in UNAVAILABLE_REASONS else "invalid_reference_snapshot"
        return comparison
    if reference is None:
        return comparison
    try:
        modes, metadata = reference_modes(reference, rows)
    except ValidationError:
        comparison["reason"] = "invalid_reference_snapshot"
        return comparison
    manual = _simulate(rows, options, propose=False, forced_modes=modes)
    comparison.update({
        **metadata, "status": "simulated", "reason": None, **manual,
        "selected_minus_manual_cost_eur": chosen["totals"]["cost_eur"] - manual["totals"]["cost_eur"],
        "candidate_minus_manual_cost_eur": candidate["totals"]["cost_eur"] - manual["totals"]["cost_eur"],
        "selected_minus_manual_ending_battery_kwh": (
            chosen["totals"]["ending_battery_kwh"] - manual["totals"]["ending_battery_kwh"]
        ),
    })
    return comparison


def build_dry_run(forecast, scenario, *, load_basis="upper") -> dict:
    if load_basis not in ("upper", "central"):
        raise ValidationError("Dry run load basis must be upper or central.")
    if type(forecast) is not dict or forecast.get("kind") != "maxxi_load_forecast_v1":
        raise ValidationError("A normalized household forecast is required.")
    report = {
        "kind": "maxxi_dry_run_v1",
        "status": "insufficient_data",
        "read_only": True,
        "device_commands_generated": False,
        "load_basis": load_basis,
        "method": "quarter_hour_lookahead_heuristic_not_global_optimum",
        "energy_basis": _ENERGY_BASIS,
        "assumptions": [
            "Input forecast and AC-equivalent PV are estimates, not guaranteed bounds.",
            "Battery capacity, reserve, efficiencies and power limits are user supplied.",
            "Price and PV inputs are frozen input snapshots, not guaranteed future values.",
            "Forecast load and PV are allocated uniformly to quarter-hour actions.",
            "Charge/hold actions are simulated, not validated CCU schedules or commands.",
            "Selected charge quarters assume available configured maximum rates; "
            "tapering and thermal limits are not modelled.",
            "No simultaneous grid charging/discharging; no battery export or export revenue.",
            "Surplus PV is charged within DC power/capacity limits, otherwise curtailed.",
            "Terminal stored energy has no monetary credit in the cost comparison.",
            "The heuristic can miss savings; it is not a globally optimal tariff solver.",
        ],
        "slots": [],
        "totals": None,
        "baseline_totals": None,
        "baseline_kind": "no_additional_grid_charging",
        "candidate_totals": None,
        "manual_schedule_comparison": {
            "status": "unavailable", "reason": "inputs_not_ready", "slots": [], "totals": None,
        },
    }
    manual_reference = None
    target = bridge_reference = None
    end_soc_percent = DEFAULT_END_SOC_TARGET_PERCENT
    protected = frozenset()
    if forecast.get("status") == "insufficient_data":
        return report
    if forecast.get("status") != "estimated":
        raise ValidationError("Forecast status is not supported for a dry run.")
    if type(scenario) is dict and scenario.get("kind") == "maxxi_planner_inputs_v1":
        manual_reference = scenario.get("manual_schedule_reference")
        target = scenario.get("daily_draft_target")
        bridge_reference = scenario.get("daily_draft_bridge_reference")
        if target is not None:
            periods = validate_no_hold_periods(scenario.get("no_hold_periods", DEFAULT_NO_HOLD_PERIODS))
            end_soc_percent = _number(
                scenario.get("end_soc_target_percent", DEFAULT_END_SOC_TARGET_PERCENT),
                minimum=0, maximum=100,
            )
        if (
            type(scenario.get("version")) is not int or scenario["version"] != 1
            or scenario.get("read_only") is not True
            or scenario.get("device_commands_generated") is not False
            or _utc(scenario.get("start")) != _utc(forecast.get("start"))
            or _utc(scenario.get("end")) != _utc(forecast.get("end"))
        ):
            raise ValidationError("A matching versioned read-only planner input bundle is required.")
        report["input_assumptions"] = scenario.get("assumptions", [])
        night_modeled = scenario.get("pv_night_zero_modeled") is True
        shading_modeled = scenario.get("pv_site_shading_zero_modeled") is True
        bias_factor = scenario.get("pv_forecast_bias_factor")
        if night_modeled or shading_modeled or bias_factor is not None:
            sources = scenario.get("sources")
            if type(sources) is not dict or type(sources.get("pv")) is not dict:
                raise ValidationError("Modeled PV inputs require PV provenance.")
            report["pv_source"] = sources["pv"]
        if bias_factor is not None:
            bias_factor = _number(bias_factor, minimum=0, maximum=2)
            if bias_factor == 0:
                raise ValidationError(
                    "A positive PV forecast bias factor is required."
                )
            report["pv_forecast_bias_factor"] = bias_factor
        if night_modeled:
            report["pv_night_zero_modeled"] = True
            report["assumptions"].append(
                "Nighttime PV zeros are solar-position model values, not provider "
                "observations."
            )
        if shading_modeled:
            if type(report["pv_source"].get("site_shading_model")) is not dict:
                raise ValidationError("Modeled site-shading zeros require site-shading provenance.")
            report["pv_site_shading_zero_modeled"] = True
            report["assumptions"].append(
                "Site-shading PV zeros are an unverified assumption near modeled sunrise or sunset, "
                "not measured or provider data; missing PV outside the enabled windows remains unknown."
            )
        if scenario.get("battery_state_source") == "app_reported_storage":
            sources = scenario.get("sources")
            battery_source = sources.get("battery") if type(sources) is dict else None
            if scenario.get("status") == "ready" and type(battery_source) is not dict:
                raise ValidationError("App-reported battery inputs require battery provenance.")
            report.update({
                "battery_state_source": "app_reported_storage",
                "battery_source": battery_source,
                "physical_semantics_verified": False,
            })
        price_basis = scenario.get("price_basis")
        if price_basis in ("net_wholesale", "epex_total_price"):
            sources = scenario.get("sources")
            if type(sources) is not dict or type(sources.get("prices")) is not dict:
                raise ValidationError("EPEX planner inputs require price provenance.")
            report.update({
                "price_basis": price_basis,
                "retail_tariff_verified": False,
                "estimated_saving_is_bill_saving": False,
                "price_source": sources["prices"],
            })
            report["assumptions"].append(
                "Costs and estimated_saving_eur use the EPEX Total Price "
                "tariff estimate, not billed prices or bill savings."
                if price_basis == "epex_total_price" else
                "Costs and estimated_saving_eur are net wholesale model values only, "
                "not billed prices or bill savings. Unknown supplier charges and taxes "
                "are not a validated zero-cost tariff."
            )
        if scenario.get("status") == "insufficient_data" and scenario.get("scenario") is None:
            return report
        if scenario.get("status") != "ready":
            raise ValidationError("Planner inputs are not ready for simulation.")
        scenario = scenario.get("scenario")
    options, tariffs = _scenario(scenario)
    forecasts = _forecast_slots(forecast, load_basis)
    rows = _expand(tariffs, forecasts)
    if target is not None:
        if type(target) is not dict or target.get("timezone") != "Europe/Berlin":
            raise ValidationError("A Berlin next-day target is required.")
        berlin = ZoneInfo("Europe/Berlin")
        target_start, target_end = _utc(target.get("start")), _utc(target.get("end"))
        local_start, local_end = target_start.astimezone(berlin), target_end.astimezone(berlin)
        if (
            local_start.time() != time.min or local_end.time() != time.min
            or local_end.date() - local_start.date() != timedelta(days=1)
            or target_end != tariffs[-1]["end"]
            or not tariffs[0]["start"] < target_start < target_end
        ):
            raise ValidationError("The next-day target must be one complete local day after the bridge.")
        bridge_count = (target_start - tariffs[0]["start"]) // _QUARTER
        bridge, rows = rows[:bridge_count], rows[bridge_count:]
        report["daily_draft_target"] = target
        report["no_hold_periods"] = periods
        local_times = [_utc(row["start"]).astimezone(berlin).strftime("%H:%M") for row in rows]
        protected = frozenset(
            index for index, wall_time in enumerate(local_times)
            if any(window[:5] <= wall_time < window[6:] for window in periods)
        )
        try:
            bridge_modes, _ = reference_modes(bridge_reference, bridge)
        except ValidationError:
            report["reason"] = "pre_midnight_schedule_unavailable"
            return report
        projected = _simulate(bridge, options, propose=False, forced_modes=bridge_modes)["totals"]
        options["initial_energy_kwh"] = projected["ending_battery_kwh"]
        no_plan = bridge_reference.get("charge_plan_mode") == "none"
        report["midnight_battery"] = {
            "basis": (
                "projected_with_pre_midnight_self_consumption_no_plan"
                if no_plan else "projected_with_saved_pre_midnight_schedule"
            ),
            "energy_kwh": options["initial_energy_kwh"],
            "observed": False,
        }
        report["assumptions"].append(
            "Charging actions and totals cover the next local day only; the stored energy "
            "at midnight is projected from captured inputs and "
            + ("ordinary self-consumption because the V2 reports no active plan."
               if no_plan else "the existing evening schedule.")
        )
    baseline = _simulate(rows, options, propose=False, protected=protected)
    candidate = _simulate(rows, options, propose=True, protected=protected)
    accepted = candidate["totals"]["cost_eur"] <= baseline["totals"]["cost_eur"]
    chosen = candidate if accepted else baseline
    proposal = "heuristic_accepted" if accepted else "baseline_used_heuristic_rejected"
    baseline_eligible = True
    if target is not None:
        minimum_ending = options["usable_capacity_kwh"] * (end_soc_percent / 100)

        def meets_target(result):
            return result["totals"]["ending_battery_kwh"] + _ENERGY_EPSILON >= minimum_ending

        baseline_eligible = meets_target(baseline)
        report["method"] = "bounded_whole_day_search_with_legacy_fallback"
        report["end_soc_target"] = {"percent": end_soc_percent, "energy_kwh": minimum_ending}
        report["baseline_meets_end_soc_target"] = baseline_eligible
        report["assumptions"].append(
            "The daily search is approximate and penalizes each charge/hold window by 0.001 EUR "
            "for ranking only; reported energy costs exclude this penalty."
        )
        report["legacy_selected_totals"] = chosen["totals"]
        if not meets_target(chosen):
            if meets_target(candidate):
                chosen, proposal = candidate, "heuristic_accepted"
            elif baseline_eligible:
                chosen, proposal = baseline, "baseline_used_heuristic_rejected"
            else:
                chosen = None
        improved = _whole_day_candidate(
            rows, options, chosen, minimum_ending=minimum_ending, protected=protected,
        )
        if improved is not None:
            candidate = chosen = improved
            proposal = "whole_day_candidate_selected"
        elif chosen is None:
            maximum = _simulate(rows, options, propose=False, forced_modes=[
                "self_consumption" if index in protected else "charge"
                for index in range(len(rows))
            ])
            if not meets_target(maximum):
                report["reason"] = "end_soc_target_unreachable"
                return report
            candidate = chosen = maximum
            proposal = "whole_day_candidate_selected"
            report["assumptions"].append(
                "The bounded search found no feasible path; all permitted charging "
                "quarters outside protected periods are used to meet the ending SOC target."
            )
    report.update({
        "status": "simulated",
        "proposal": proposal,
        "battery_options": options,
        "slots": chosen["slots"],
        "totals": chosen["totals"],
        "baseline_totals": baseline["totals"],
        "candidate_totals": candidate["totals"],
        "manual_schedule_comparison": _manual_comparison(
            manual_reference, rows, options, chosen, candidate,
            report.get("price_basis", "configured_eur_per_kwh"),
        ),
        "estimated_saving_eur": (
            baseline["totals"]["cost_eur"] - chosen["totals"]["cost_eur"]
            if baseline_eligible else None
        ),
    })
    return report
