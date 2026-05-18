"""Open-Meteo（淀川区）外気温に応じて Nature Remo のエアコン設定を更新する。"""

from __future__ import annotations

import base64
import hmac
import json
import math
import os
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import boto3

from auto_control import decide_aircon_control, next_profile, profile_to_aircon_form

ddb = boto3.resource("dynamodb")
secrets = boto3.client("secretsmanager")

STATE_PK = "singleton"
READING_PREFIX = "reading#"

OPEN_METEO_URL = (
    "https://api.open-meteo.com/v1/forecast"
    "?latitude={lat}&longitude={lon}&current=temperature_2m,relative_humidity_2m&timezone={tz}"
)


def _float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    return float(raw)


def _int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    return int(raw)


def _http_json(url: str, headers: dict[str, str] | None = None, timeout: int = 20) -> Any:
    req = urllib.request.Request(url, headers=headers or {})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _http_form_post(url: str, form: dict[str, str], headers: dict[str, str], timeout: int = 25) -> tuple[int, str]:
    body = urllib.parse.urlencode(form).encode("utf-8")
    req = urllib.request.Request(url, data=body, method="POST", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.getcode(), resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        err_body = e.read().decode("utf-8", errors="replace") if e.fp else ""
        return e.code, err_body


def fetch_outdoor_weather() -> dict[str, float]:
    lat = os.environ["LATITUDE"]
    lon = os.environ["LONGITUDE"]
    tz = urllib.parse.quote(os.environ.get("TIMEZONE", "Asia/Tokyo"), safe="")
    url = OPEN_METEO_URL.format(lat=lat, lon=lon, tz=tz)
    data = _http_json(url)
    current = data["current"]
    outdoor_temp_c = float(current["temperature_2m"])
    outdoor_humidity_percent = float(current["relative_humidity_2m"])
    return {
        "outdoor_temp_c": outdoor_temp_c,
        "outdoor_humidity_percent": outdoor_humidity_percent,
        "outdoor_dew_point_c": dew_point_c(outdoor_temp_c, outdoor_humidity_percent),
    }


def dew_point_c(temp_c: float | None, humidity_percent: float | None) -> float | None:
    if temp_c is None or humidity_percent is None or humidity_percent <= 0:
        return None
    humidity = min(max(humidity_percent, 0.1), 100.0)
    a = 17.62
    b = 243.12
    gamma = (a * temp_c / (b + temp_c)) + math.log(humidity / 100.0)
    return round((b * gamma) / (a - gamma), 2)


def add_room_dew_point(room: dict[str, Any]) -> dict[str, Any]:
    room = dict(room)
    room["room_dew_point_c"] = dew_point_c(room.get("room_temp_c"), room.get("room_humidity_percent"))
    return room


def fetch_outdoor_temp_c() -> float:
    return fetch_outdoor_weather()["outdoor_temp_c"]


def fetch_room_sensor(token: str) -> dict[str, Any]:
    data = _http_json(
        "https://api.nature.global/1/devices",
        headers={"Authorization": f"Bearer {token}"},
    )
    for device in data:
        events = device.get("newest_events") or {}
        temp = events.get("te", {}).get("val")
        humidity = events.get("hu", {}).get("val")
        if temp is not None or humidity is not None:
            return add_room_dew_point(
                {
                    "device_id": device.get("id"),
                    "device_name": device.get("name"),
                    "room_temp_c": float(temp) if temp is not None else None,
                    "room_humidity_percent": float(humidity) if humidity is not None else None,
                }
            )
    raise ValueError("Nature Remo の室温・湿度センサー値が見つかりません。")


def _normalize_aircon_settings(settings: dict[str, Any]) -> dict[str, Any]:
    return {
        "aircon_operation_mode": settings.get("mode") or settings.get("operation_mode"),
        "aircon_temperature": settings.get("temp") or settings.get("temperature"),
        "aircon_air_volume": settings.get("vol") or settings.get("air_volume"),
        "aircon_button": settings.get("button"),
    }


def fetch_aircon_settings(token: str, appliance_id: str) -> dict[str, Any]:
    appliances = _http_json(
        "https://api.nature.global/1/appliances",
        headers={"Authorization": f"Bearer {token}"},
    )
    for appliance in appliances:
        if appliance.get("id") == appliance_id:
            settings = appliance.get("settings") or {}
            if not isinstance(settings, dict):
                return {}
            return _normalize_aircon_settings(settings)
    raise ValueError("Secrets の appliance_id に一致する Nature Remo appliance が見つかりません。")


def load_secret_config() -> dict[str, Any]:
    arn = os.environ["SECRET_ARN"]
    blob = secrets.get_secret_value(SecretId=arn)["SecretString"]
    return json.loads(blob)


def load_credentials() -> tuple[str, str]:
    cfg = load_secret_config()
    token = (cfg.get("nature_token") or "").strip()
    appliance_id = (cfg.get("appliance_id") or "").strip()
    if not token or not appliance_id:
        raise ValueError("Secrets に nature_token と appliance_id を設定してください。")
    return token, appliance_id


def load_dashboard_credentials() -> tuple[str, str]:
    cfg = load_secret_config()
    username = (cfg.get("dashboard_username") or "").strip()
    password = (cfg.get("dashboard_password") or "").strip()
    if not username or not password:
        raise ValueError("Secrets に dashboard_username と dashboard_password を設定してください。")
    return username, password


def get_state_item() -> dict[str, Any]:
    table = ddb.Table(os.environ["STATE_TABLE_NAME"])
    res = table.get_item(Key={"pk": STATE_PK})
    return res.get("Item") or {}


def put_state_item(item: dict[str, Any]) -> None:
    table = ddb.Table(os.environ["STATE_TABLE_NAME"])
    table.put_item(Item=item)


def _ddb_decimal(value: float) -> Decimal:
    return Decimal(str(value))


def _optional_ddb_decimal(value: float | None) -> Decimal | None:
    if value is None:
        return None
    return _ddb_decimal(value)


def _optional_ddb_decimal_from_text(value: Any) -> Decimal | None:
    if value in (None, ""):
        return None
    try:
        return _ddb_decimal(float(value))
    except (TypeError, ValueError):
        return None


def _json_safe(value: Any) -> Any:
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, dict):
        return {k: _json_safe(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_json_safe(v) for v in value]
    return value


def _state_float(item: dict[str, Any], name: str, default: float) -> float:
    raw = item.get(name)
    if raw in (None, ""):
        return default
    try:
        return float(raw)
    except (TypeError, ValueError):
        return default


def dashboard_config(item: dict[str, Any] | None = None) -> dict[str, Any]:
    item = item or {}
    return {
        "room_temp_lower_c": _state_float(item, "room_temp_lower_c", _float("ROOM_TEMP_LOWER_C", 20.0)),
        "room_temp_upper_c": _state_float(item, "room_temp_upper_c", _float("ROOM_TEMP_UPPER_C", 28.0)),
        "room_humidity_lower_percent": _state_float(
            item, "room_humidity_lower_percent", _float("ROOM_HUMIDITY_LOWER_PERCENT", 40.0)
        ),
        "room_humidity_upper_percent": _state_float(
            item, "room_humidity_upper_percent", _float("ROOM_HUMIDITY_UPPER_PERCENT", 60.0)
        ),
    }


def put_reading_item(
    *,
    measured_at: str,
    outdoor: dict[str, float],
    room: dict[str, Any] | None,
    aircon: dict[str, Any] | None,
    room_error: str | None,
) -> None:
    retention_days = _int("HISTORY_RETENTION_DAYS", 1095)
    item = {
        "pk": READING_PREFIX + measured_at,
        "kind": "reading",
        "measured_at": measured_at,
        "outdoor_temp_c": _ddb_decimal(outdoor["outdoor_temp_c"]),
        "outdoor_humidity_percent": _ddb_decimal(outdoor["outdoor_humidity_percent"]),
        "outdoor_dew_point_c": _optional_ddb_decimal(outdoor.get("outdoor_dew_point_c")),
        "expires_at": int((datetime.now(timezone.utc) + timedelta(days=retention_days)).timestamp()),
    }
    if room:
        item.update(
            {
                "device_id": room.get("device_id"),
                "device_name": room.get("device_name"),
                "room_temp_c": _optional_ddb_decimal(room.get("room_temp_c")),
                "room_humidity_percent": _optional_ddb_decimal(room.get("room_humidity_percent")),
                "room_dew_point_c": _optional_ddb_decimal(room.get("room_dew_point_c")),
            }
        )
    if aircon:
        aircon_temp = aircon.get("aircon_temperature")
        item.update(
            {
                "aircon_operation_mode": aircon.get("aircon_operation_mode"),
                "aircon_temperature": _optional_ddb_decimal_from_text(aircon_temp),
                "aircon_air_volume": aircon.get("aircon_air_volume"),
                "aircon_button": aircon.get("aircon_button"),
            }
        )
    if room_error:
        item["room_error"] = room_error
    put_state_item(item)


def list_readings(hours: int = 24) -> list[dict[str, Any]]:
    hours = max(1, min(hours, 24 * 30))
    cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
    table = ddb.Table(os.environ["STATE_TABLE_NAME"])
    items: list[dict[str, Any]] = []
    kwargs: dict[str, Any] = {}

    while True:
        res = table.scan(**kwargs)
        for item in res.get("Items", []):
            pk = item.get("pk", "")
            measured_at = item.get("measured_at")
            if not isinstance(pk, str) or not pk.startswith(READING_PREFIX) or not isinstance(measured_at, str):
                continue
            measured = datetime.fromisoformat(measured_at)
            if measured >= cutoff:
                items.append(item)
        last_key = res.get("LastEvaluatedKey")
        if not last_key:
            break
        kwargs["ExclusiveStartKey"] = last_key

    items.sort(key=lambda item: item.get("measured_at", ""))
    return items


def apply_nature_aircon(token: str, appliance_id: str, profile: str) -> None:
    url = f"https://api.nature.global/1/appliances/{appliance_id}/aircon_settings"
    form = profile_to_aircon_form(profile)
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/x-www-form-urlencoded",
    }
    code, body = _http_form_post(url, form, headers)
    if code >= 300:
        raise RuntimeError(f"Nature API エラー HTTP {code}: {body[:500]}")


def apply_nature_aircon_form(token: str, appliance_id: str, form: dict[str, str]) -> None:
    url = f"https://api.nature.global/1/appliances/{appliance_id}/aircon_settings"
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/x-www-form-urlencoded",
    }
    code, body = _http_form_post(url, form, headers)
    if code >= 300:
        raise RuntimeError(f"Nature API エラー HTTP {code}: {body[:500]}")


def _event_json_body(event: dict[str, Any]) -> dict[str, Any]:
    body = event.get("body") or "{}"
    if event.get("isBase64Encoded"):
        raise ValueError("base64 encoded body is not supported")
    data = json.loads(body)
    if not isinstance(data, dict):
        raise ValueError("JSON body must be an object")
    return data


def build_manual_aircon_form(payload: dict[str, Any]) -> dict[str, str]:
    button = str(payload.get("button") or "").strip()
    if button == "power-off":
        return {"button": "power-off"}

    mode = str(payload.get("operation_mode") or "").strip()
    temperature = str(payload.get("temperature") or "").strip()
    air_volume = str(payload.get("air_volume") or "").strip()

    if mode not in {"cool", "warm", "dry", "blow"}:
        raise ValueError("operation_mode must be one of cool, warm, dry, blow")
    if air_volume not in {"auto", "1", "2", "3", "4", "5"}:
        raise ValueError("air_volume must be one of auto, 1, 2, 3, 4, 5")
    try:
        temp_value = int(temperature)
    except ValueError as exc:
        raise ValueError("temperature must be an integer") from exc
    if temp_value < 16 or temp_value > 30:
        raise ValueError("temperature must be between 16 and 30")

    return {
        "operation_mode": mode,
        "temperature": str(temp_value),
        "air_volume": air_volume,
        "button": "",
    }


def aircon_settings_to_form(aircon: dict[str, Any] | None) -> dict[str, str] | None:
    if not aircon:
        return None
    mode = aircon.get("aircon_operation_mode")
    temp = aircon.get("aircon_temperature")
    volume = aircon.get("aircon_air_volume") or "auto"
    if not mode or temp in (None, ""):
        return None
    return {
        "operation_mode": str(mode),
        "temperature": str(int(float(temp))),
        "air_volume": str(volume),
        "button": "",
    }


def state_saved_aircon_form(state: dict[str, Any]) -> dict[str, str] | None:
    raw = state.get("last_known_aircon_form")
    if not isinstance(raw, dict):
        return None
    try:
        return build_manual_aircon_form(raw)
    except ValueError:
        return None


def handle_aircon_control_api(event: dict[str, Any]) -> dict[str, Any]:
    try:
        payload = _event_json_body(event)
        form = build_manual_aircon_form(payload)
        token, appliance_id = load_credentials()
        apply_nature_aircon_form(token, appliance_id, form)
    except (ValueError, json.JSONDecodeError) as e:
        return json_response({"ok": False, "error": str(e)}, status_code=400)
    except Exception as e:  # noqa: BLE001 - 操作失敗を画面へ返す
        return json_response({"ok": False, "error": str(e)}, status_code=502)

    now_iso = datetime.now(timezone.utc).isoformat()
    state = get_state_item()
    aircon_state = _normalize_aircon_settings(form)
    aircon_state["aircon_temperature"] = _optional_ddb_decimal_from_text(aircon_state.get("aircon_temperature"))
    state.update(
        {
            "pk": STATE_PK,
            "last_manual_aircon_at": now_iso,
            "last_manual_aircon_form": form,
            **aircon_state,
            "last_known_aircon_form": form if form.get("button") != "power-off" else state.get("last_known_aircon_form"),
            "last_known_aircon_at": now_iso if form.get("button") != "power-off" else state.get("last_known_aircon_at"),
            "last_error": None,
        }
    )
    put_state_item(state)
    return json_response({"ok": True, "applied": form, "applied_at": now_iso})


def handle_config_api(event: dict[str, Any]) -> dict[str, Any]:
    try:
        payload = _event_json_body(event)
        lower = float(payload.get("room_temp_lower_c"))
        upper = float(payload.get("room_temp_upper_c"))
        humidity_lower = float(payload.get("room_humidity_lower_percent"))
        humidity_upper = float(payload.get("room_humidity_upper_percent"))
    except (TypeError, ValueError, json.JSONDecodeError) as e:
        return json_response({"ok": False, "error": f"invalid room bounds: {e}"}, status_code=400)

    if lower < 0 or upper > 40 or lower >= upper:
        return json_response({"ok": False, "error": "room_temp_lower_c must be less than room_temp_upper_c, within 0-40"}, status_code=400)
    if humidity_lower < 0 or humidity_upper > 100 or humidity_lower >= humidity_upper:
        return json_response(
            {
                "ok": False,
                "error": "room_humidity_lower_percent must be less than room_humidity_upper_percent, within 0-100",
            },
            status_code=400,
        )

    state = get_state_item()
    state.update(
        {
            "pk": STATE_PK,
            "room_temp_lower_c": _ddb_decimal(lower),
            "room_temp_upper_c": _ddb_decimal(upper),
            "room_humidity_lower_percent": _ddb_decimal(humidity_lower),
            "room_humidity_upper_percent": _ddb_decimal(humidity_upper),
        }
    )
    put_state_item(state)
    return json_response({"ok": True, "config": dashboard_config(state)})


def handle_aircon_restart(event: dict[str, Any] | None = None) -> dict[str, Any]:
    event = event or {}
    token, appliance_id = load_credentials()
    state = get_state_item()
    current_aircon = fetch_aircon_settings(token, appliance_id)
    form = aircon_settings_to_form(current_aircon)
    source = "current"

    if form is None:
        form = state_saved_aircon_form(state)
        source = "saved"
    if form is None:
        profile = state.get("profile") if isinstance(state.get("profile"), str) else "MILD"
        form = profile_to_aircon_form(profile)
        source = f"profile:{profile}"

    now_iso = datetime.now(timezone.utc).isoformat()
    dry_run = bool(event.get("dry_run"))
    if not dry_run:
        apply_nature_aircon_form(token, appliance_id, form)

    aircon_state = _normalize_aircon_settings(form)
    aircon_state["aircon_temperature"] = _optional_ddb_decimal_from_text(aircon_state.get("aircon_temperature"))
    state.update(
        {
            "pk": STATE_PK,
            **aircon_state,
            "last_aircon_restart_at": now_iso,
            "last_aircon_restart_source": source,
            "last_aircon_restart_dry_run": dry_run,
            "last_known_aircon_form": form,
            "last_known_aircon_at": now_iso,
            "last_error": None,
        }
    )
    put_state_item(state)
    return {"ok": True, "applied": form, "applied_at": now_iso, "source": source, "dry_run": dry_run}


def handle_schedule() -> dict[str, Any]:
    outdoor = fetch_outdoor_weather()
    token, appliance_id = load_credentials()
    room: dict[str, Any] | None = None
    aircon: dict[str, Any] | None = None
    room_error: str | None = None
    aircon_error: str | None = None
    try:
        room = fetch_room_sensor(token)
    except Exception as e:  # noqa: BLE001 - センサー取得エラーは制御自体を止めない
        room_error = str(e)
    try:
        aircon = fetch_aircon_settings(token, appliance_id)
    except Exception as e:  # noqa: BLE001 - 設定取得エラーは制御自体を止めない
        aircon_error = str(e)

    prev = get_state_item()
    prev_profile = prev.get("profile")
    profile = prev_profile if isinstance(prev_profile, str) else next_profile(outdoor["outdoor_temp_c"], None)

    applied = False
    error_message = ""

    now_iso = datetime.now(timezone.utc).isoformat()
    config = dashboard_config(prev)
    auto_decision = decide_aircon_control(
        room=room,
        aircon=aircon,
        config=config,
        state=prev,
        now=datetime.fromisoformat(now_iso),
    )
    auto_control_reason = None
    temperature_adjusted = False
    if auto_decision:
        form = auto_decision["form"]
        auto_control_reason = str(auto_decision.get("reason") or "")
        temperature_adjusted = bool(auto_decision.get("temperature_adjusted"))
        try:
            apply_nature_aircon_form(token, appliance_id, form)
            applied = True
            aircon = _normalize_aircon_settings(form)
        except Exception as e:  # noqa: BLE001 - 自動制御エラーを記録する
            error_message = str(e)

    last_known_form = aircon_settings_to_form(aircon) or state_saved_aircon_form(prev)
    put_reading_item(measured_at=now_iso, outdoor=outdoor, room=room, aircon=aircon, room_error=room_error)
    put_state_item(
        {
            "pk": STATE_PK,
            "profile": profile,
            "outdoor_temp_c": _ddb_decimal(outdoor["outdoor_temp_c"]),
            "outdoor_humidity_percent": _ddb_decimal(outdoor["outdoor_humidity_percent"]),
            "outdoor_dew_point_c": _optional_ddb_decimal(outdoor.get("outdoor_dew_point_c")),
            "room_temp_c": _optional_ddb_decimal(room.get("room_temp_c") if room else None),
            "room_humidity_percent": _optional_ddb_decimal(room.get("room_humidity_percent") if room else None),
            "room_dew_point_c": _optional_ddb_decimal(room.get("room_dew_point_c") if room else None),
            "aircon_operation_mode": aircon.get("aircon_operation_mode") if aircon else None,
            "aircon_temperature": _optional_ddb_decimal_from_text(aircon.get("aircon_temperature") if aircon else None),
            "aircon_air_volume": aircon.get("aircon_air_volume") if aircon else None,
            "aircon_button": aircon.get("aircon_button") if aircon else None,
            "last_known_aircon_form": last_known_form,
            "last_known_aircon_at": now_iso if last_known_form else prev.get("last_known_aircon_at"),
            "last_auto_control_reason": auto_control_reason or prev.get("last_auto_control_reason"),
            "last_auto_control_at": now_iso if applied and auto_control_reason else prev.get("last_auto_control_at"),
            "last_temperature_adjusted_at": now_iso if applied and temperature_adjusted else prev.get("last_temperature_adjusted_at"),
            "room_temp_lower_c": _ddb_decimal(config["room_temp_lower_c"]),
            "room_temp_upper_c": _ddb_decimal(config["room_temp_upper_c"]),
            "room_humidity_lower_percent": _ddb_decimal(config["room_humidity_lower_percent"]),
            "room_humidity_upper_percent": _ddb_decimal(config["room_humidity_upper_percent"]),
            "last_evaluated_at": now_iso,
            "last_applied_change": applied,
            "last_error": error_message or room_error or aircon_error or None,
        }
    )

    return {
        **outdoor,
        "room": room,
        "aircon": aircon,
        "profile": profile,
        "applied_change": applied,
        "auto_control_reason": auto_control_reason,
        "error": error_message or room_error or aircon_error or None,
    }


def handle_http() -> dict[str, Any]:
    item = get_state_item()
    body = {
        "location": {
            "label": os.environ.get("LOCATION_LABEL", "Configured location"),
            "latitude": os.environ.get("LATITUDE"),
            "longitude": os.environ.get("LONGITUDE"),
        },
        "config": dashboard_config(item),
        "state": item,
    }
    return json_response(body)


def json_response(body: Any, status_code: int = 200) -> dict[str, Any]:
    return {
        "statusCode": status_code,
        "headers": {
            "Content-Type": "application/json; charset=utf-8",
            "Cache-Control": "no-store",
        },
        "body": json.dumps(_json_safe(body), ensure_ascii=False),
    }


def html_response(body: str) -> dict[str, Any]:
    return {
        "statusCode": 200,
        "headers": {
            "Content-Type": "text/html; charset=utf-8",
            "Cache-Control": "no-store",
        },
        "body": body,
    }


def unauthorized_response() -> dict[str, Any]:
    return {
        "statusCode": 401,
        "headers": {
            "Content-Type": "text/plain; charset=utf-8",
            "Cache-Control": "no-store",
            "WWW-Authenticate": 'Basic realm="Nature Remo Dashboard", charset="UTF-8"',
        },
        "body": "Authentication required.",
    }


def _headers_lower(event: dict[str, Any]) -> dict[str, str]:
    headers = event.get("headers") or {}
    if not isinstance(headers, dict):
        return {}
    return {str(key).lower(): str(value) for key, value in headers.items()}


def is_authorized_http_request(event: dict[str, Any]) -> bool:
    header = _headers_lower(event).get("authorization", "")
    if not header.startswith("Basic "):
        return False

    try:
        decoded = base64.b64decode(header.removeprefix("Basic ").strip(), validate=True).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return False

    username, sep, password = decoded.partition(":")
    if not sep:
        return False

    expected_username, expected_password = load_dashboard_credentials()
    return hmac.compare_digest(username, expected_username) and hmac.compare_digest(password, expected_password)


def handle_readings_api(event: dict[str, Any]) -> dict[str, Any]:
    params = event.get("queryStringParameters") or {}
    try:
        hours = int(params.get("hours", "24"))
    except ValueError:
        hours = 24
    item = get_state_item()
    body = {
        "location": {
            "label": os.environ.get("LOCATION_LABEL", "Configured location"),
            "latitude": os.environ.get("LATITUDE"),
            "longitude": os.environ.get("LONGITUDE"),
        },
        "config": dashboard_config(item),
        "state": item,
        "readings": list_readings(hours=hours),
    }
    return json_response(body)


DASHBOARD_HTML = """<!doctype html>
<html lang="ja">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Nature Remo 室内温湿度ダッシュボード</title>
  <script src="https://cdn.jsdelivr.net/npm/chart.js@4.4.1/dist/chart.umd.min.js"></script>
  <style>
    :root { color-scheme: light dark; font-family: system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; }
    body { margin: 0; background: #0f172a; color: #e5e7eb; }
    main { max-width: 1100px; margin: 0 auto; padding: 28px 20px 44px; }
    h1 { margin: 0 0 8px; font-size: 26px; }
    h2 { margin: 0 0 10px; font-size: 19px; }
    .muted { color: #94a3b8; }
    .cards { display: grid; grid-template-columns: repeat(auto-fit, minmax(190px, 1fr)); gap: 14px; margin: 22px 0; }
    .card { background: #111827; border: 1px solid #1f2937; border-radius: 16px; padding: 16px; box-shadow: 0 10px 30px rgb(0 0 0 / 20%); }
    .label { color: #94a3b8; font-size: 13px; }
    .value { font-size: 30px; font-weight: 700; margin-top: 6px; }
    .chart-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(420px, 1fr)); gap: 16px; }
    .chart-wrap { background: #111827; border: 1px solid #1f2937; border-radius: 16px; padding: 16px; }
    .chart-box { position: relative; height: 280px; }
    .chart-box canvas { display: block; width: 100% !important; height: 100% !important; }
    .toolbar { display: flex; gap: 10px; align-items: center; justify-content: space-between; margin: 16px 0; flex-wrap: wrap; }
    button, input, select { border: 1px solid #334155; border-radius: 10px; background: #172033; color: #e5e7eb; padding: 9px 12px; }
    button { cursor: pointer; }
    button:disabled { cursor: wait; opacity: 0.65; }
    .control-panel { background: #111827; border: 1px solid #1f2937; border-radius: 16px; padding: 16px; margin: 0 0 22px; }
    .control-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 12px; align-items: end; }
    .control-grid label { display: grid; gap: 6px; color: #94a3b8; font-size: 13px; }
    .control-actions { display: flex; gap: 10px; flex-wrap: wrap; }
    .bounds { display: flex; gap: 10px; flex-wrap: wrap; align-items: end; }
    .bounds label { display: grid; gap: 6px; color: #94a3b8; font-size: 13px; }
    .bounds input { width: 90px; }
    .primary { background: #2563eb; border-color: #3b82f6; }
    .danger { background: #7f1d1d; border-color: #b91c1c; }
    .status { color: #bfdbfe; white-space: pre-wrap; }
    .error { color: #fecaca; white-space: pre-wrap; }
  </style>
</head>
<body>
  <main>
    <h1>Nature Remo 室内温湿度ダッシュボード</h1>
    <div class="muted">2分ごとに Nature Remo の室温・湿度と Open-Meteo の外気温を記録します。</div>

    <section class="cards">
      <div class="card"><div class="label">室温</div><div class="value" id="roomTemp">--</div></div>
      <div class="card"><div class="label">室内湿度</div><div class="value" id="humidity">--</div></div>
      <div class="card"><div class="label">外気温</div><div class="value" id="outdoorTemp">--</div></div>
      <div class="card"><div class="label">外気湿度</div><div class="value" id="outdoorHumidity">--</div></div>
      <div class="card"><div class="label">設定温度</div><div class="value" id="airconTemp">--</div></div>
      <div class="card"><div class="label">運転状態</div><div class="value" id="airconMode">--</div></div>
      <div class="card"><div class="label">制御状態</div><div class="value" id="profile">--</div></div>
    </section>

    <section class="control-panel">
      <h2>エアコン操作</h2>
      <p class="muted">Nature Remo に直接操作を送ります。送信後も2分ごとの自動制御が次回以降に上書きする場合があります。</p>
      <div class="control-grid">
        <label>
          運転モード
          <select id="operationMode">
            <option value="cool">冷房</option>
            <option value="warm">暖房</option>
            <option value="dry">除湿</option>
            <option value="blow">送風</option>
          </select>
        </label>
        <label>
          設定温度
          <select id="temperature">
            <option value="16">16℃</option>
            <option value="17">17℃</option>
            <option value="18">18℃</option>
            <option value="19">19℃</option>
            <option value="20">20℃</option>
            <option value="21">21℃</option>
            <option value="22">22℃</option>
            <option value="23">23℃</option>
            <option value="24">24℃</option>
            <option value="25" selected>25℃</option>
            <option value="26">26℃</option>
            <option value="27">27℃</option>
            <option value="28">28℃</option>
            <option value="29">29℃</option>
            <option value="30">30℃</option>
          </select>
        </label>
        <label>
          風量
          <select id="airVolume">
            <option value="auto">自動</option>
            <option value="1">1</option>
            <option value="2">2</option>
            <option value="3">3</option>
            <option value="4">4</option>
            <option value="5">5</option>
          </select>
        </label>
        <div class="control-actions">
          <button class="primary" id="applyAircon">設定を送信</button>
          <button class="danger" id="powerOffAircon">停止</button>
        </div>
      </div>
      <p class="status" id="airconStatus"></p>
    </section>

    <div class="toolbar">
      <div>
        <label for="hours">表示期間 </label>
        <select id="hours">
          <option value="1">1時間</option>
          <option value="3" selected>3時間</option>
          <option value="6">6時間</option>
          <option value="24">24時間</option>
          <option value="168">7日</option>
          <option value="720">30日</option>
        </select>
      </div>
      <div class="bounds">
        <label>
          室温下限
          <input id="roomLower" type="number" step="0.5" min="0" max="40">
        </label>
        <label>
          室温上限
          <input id="roomUpper" type="number" step="0.5" min="0" max="40">
        </label>
        <label>
          室内湿度下限
          <input id="humidityLower" type="number" step="1" min="0" max="100">
        </label>
        <label>
          室内湿度上限
          <input id="humidityUpper" type="number" step="1" min="0" max="100">
        </label>
        <button id="saveBounds">上下限を反映</button>
      </div>
      <button id="reload">再読み込み</button>
    </div>

    <section class="chart-grid">
      <div class="chart-wrap">
        <h2>室温・設定温度</h2>
        <div class="chart-box"><canvas id="roomTempChart"></canvas></div>
      </div>
      <div class="chart-wrap">
        <h2>外気温</h2>
        <div class="chart-box"><canvas id="outdoorTempChart"></canvas></div>
      </div>
      <div class="chart-wrap">
        <h2>室内湿度</h2>
        <div class="chart-box"><canvas id="roomHumidityChart"></canvas></div>
      </div>
      <div class="chart-wrap">
        <h2>外気湿度</h2>
        <div class="chart-box"><canvas id="outdoorHumidityChart"></canvas></div>
      </div>
      <div class="chart-wrap">
        <h2>露点温度</h2>
        <div class="chart-box"><canvas id="dewPointChart"></canvas></div>
      </div>
    </section>

    <p class="muted" id="updatedAt"></p>
    <p class="error" id="error"></p>
  </main>

  <script>
    const charts = {};
    let latestData = null;

    function fmt(value, unit) {
      return value === null || value === undefined ? '--' : `${Number(value).toFixed(1)}${unit}`;
    }

    function modeLabel(mode) {
      return {
        auto: '自動',
        cool: '冷房',
        warm: '暖房',
        dry: '除湿',
        blow: '送風',
      }[mode] || mode || '--';
    }

    function modeColor(mode) {
      return {
        cool: '#38bdf8',
        warm: '#fb7185',
        dry: '#a78bfa',
        blow: '#94a3b8',
        auto: '#22c55e',
      }[mode] || '#64748b';
    }

    function num(value) {
      return value === null || value === undefined || value === '' ? null : Number(value);
    }

    function dewPoint(tempC, humidityPercent) {
      const temp = num(tempC);
      const humidityValue = num(humidityPercent);
      if (temp === null || humidityValue === null || humidityValue <= 0) return null;
      const humidity = Math.min(Math.max(humidityValue, 0.1), 100);
      const a = 17.62;
      const b = 243.12;
      const gamma = (a * temp / (b + temp)) + Math.log(humidity / 100);
      return (b * gamma) / (a - gamma);
    }

    function getBounds(config) {
      const defaultLower = config?.room_temp_lower_c ?? 20;
      const defaultUpper = config?.room_temp_upper_c ?? 28;
      const defaultHumidityLower = config?.room_humidity_lower_percent ?? 40;
      const defaultHumidityUpper = config?.room_humidity_upper_percent ?? 60;
      const lower = Number(defaultLower);
      const upper = Number(defaultUpper);
      const humidityLower = Number(defaultHumidityLower);
      const humidityUpper = Number(defaultHumidityUpper);
      return { lower, upper, humidityLower, humidityUpper };
    }

    function setBoundsInputs(config) {
      const { lower, upper, humidityLower, humidityUpper } = getBounds(config);
      document.getElementById('roomLower').value = lower;
      document.getElementById('roomUpper').value = upper;
      document.getElementById('humidityLower').value = humidityLower;
      document.getElementById('humidityUpper').value = humidityUpper;
    }

    function chartOptions(title, yTitle, min = undefined, max = undefined) {
      return {
        responsive: true,
        maintainAspectRatio: false,
        interaction: { mode: 'index', intersect: false },
        scales: {
          x: {
            type: 'category',
            ticks: { maxRotation: 0, autoSkip: true, maxTicksLimit: 8 },
            grid: { color: '#1f2937' },
          },
          y: {
            type: 'linear',
            min,
            max,
            title: { display: true, text: yTitle },
            grid: { color: '#334155' },
          },
        },
        plugins: {
          legend: { labels: { color: '#e5e7eb' } },
          tooltip: {
            callbacks: {
              afterLabel(context) {
                const mode = context.dataset.modes?.[context.dataIndex];
                return mode ? `運転状態: ${modeLabel(mode)}` : '';
              },
            },
          },
        },
      };
    }

    function destroyChart(id) {
      if (charts[id]) charts[id].destroy();
    }

    function lineDataset(label, readings, field, color, options = {}) {
      return {
        label,
        data: readings.map(r => num(r[field])),
        modes: readings.map(r => r.aircon_operation_mode),
        borderColor: color,
        backgroundColor: `${color}33`,
        tension: 0.25,
        spanGaps: true,
        ...options,
      };
    }

    function computedDataset(label, readings, compute, color, options = {}) {
      return {
        label,
        data: readings.map(compute),
        modes: readings.map(r => r.aircon_operation_mode),
        borderColor: color,
        backgroundColor: `${color}33`,
        tension: 0.25,
        spanGaps: true,
        ...options,
      };
    }

    function constantDataset(label, readings, value, color, options = {}) {
      return {
        label,
        data: readings.map(() => value),
        borderColor: color,
        backgroundColor: `${color}22`,
        pointRadius: 0,
        borderWidth: 2,
        ...options,
      };
    }

    function renderCharts(data) {
      const readings = data.readings || [];
      const labels = readings.map(r => new Date(r.measured_at).toLocaleString());
      const { lower, upper, humidityLower, humidityUpper } = getBounds(data.config || {});

      destroyChart('roomTemp');
      charts.roomTemp = new Chart(document.getElementById('roomTempChart'), {
        type: 'line',
        data: {
          labels,
          datasets: [
            lineDataset('室温 ℃', readings, 'room_temp_c', '#38bdf8', {
              segment: {
                borderColor: ctx => modeColor(ctx.chart.data.datasets[ctx.datasetIndex].modes?.[ctx.p0DataIndex]),
              },
            }),
            lineDataset('設定温度 ℃', readings, 'aircon_temperature', '#facc15', {
              borderDash: [8, 5],
              pointRadius: 2,
            }),
            constantDataset('室温下限 ℃', readings, lower, '#ef4444', { borderDash: [4, 4] }),
            constantDataset('室温上限 ℃', readings, upper, '#ef4444', { borderDash: [4, 4] }),
          ],
        },
        options: chartOptions('room', '温度 ℃'),
      });

      destroyChart('outdoorTemp');
      charts.outdoorTemp = new Chart(document.getElementById('outdoorTempChart'), {
        type: 'line',
        data: { labels, datasets: [lineDataset('外気温 ℃', readings, 'outdoor_temp_c', '#f97316')] },
        options: chartOptions('outdoor', '温度 ℃'),
      });

      destroyChart('roomHumidity');
      charts.roomHumidity = new Chart(document.getElementById('roomHumidityChart'), {
        type: 'line',
        data: {
          labels,
          datasets: [
            lineDataset('室内湿度 %', readings, 'room_humidity_percent', '#a78bfa'),
            constantDataset('室内湿度下限 %', readings, humidityLower, '#ef4444', { borderDash: [4, 4] }),
            constantDataset('室内湿度上限 %', readings, humidityUpper, '#ef4444', { borderDash: [4, 4] }),
          ],
        },
        options: chartOptions('roomHumidity', '湿度 %', 30, 70),
      });

      destroyChart('outdoorHumidity');
      charts.outdoorHumidity = new Chart(document.getElementById('outdoorHumidityChart'), {
        type: 'line',
        data: { labels, datasets: [lineDataset('外気湿度 %', readings, 'outdoor_humidity_percent', '#2dd4bf')] },
        options: chartOptions('outdoorHumidity', '湿度 %'),
      });

      destroyChart('dewPoint');
      charts.dewPoint = new Chart(document.getElementById('dewPointChart'), {
        type: 'line',
        data: {
          labels,
          datasets: [
            computedDataset(
              '室内露点 ℃',
              readings,
              r => num(r.room_dew_point_c) ?? dewPoint(r.room_temp_c, r.room_humidity_percent),
              '#60a5fa'
            ),
            computedDataset(
              '外気露点 ℃',
              readings,
              r => num(r.outdoor_dew_point_c) ?? dewPoint(r.outdoor_temp_c, r.outdoor_humidity_percent),
              '#fb923c'
            ),
          ],
        },
        options: chartOptions('dewPoint', '露点温度 ℃'),
      });
    }

    function setAirconBusy(busy) {
      document.getElementById('applyAircon').disabled = busy;
      document.getElementById('powerOffAircon').disabled = busy;
    }

    async function postAircon(payload) {
      setAirconBusy(true);
      document.getElementById('airconStatus').textContent = '送信中...';
      document.getElementById('error').textContent = '';
      try {
        const res = await fetch('/api/aircon', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload),
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok || !data.ok) throw new Error(data.error || `API error: ${res.status}`);
        document.getElementById('airconStatus').textContent = `送信しました: ${new Date(data.applied_at).toLocaleString()}`;
        await load();
      } catch (err) {
        document.getElementById('airconStatus').textContent = '';
        document.getElementById('error').textContent = `エアコン操作エラー: ${err.message}`;
      } finally {
        setAirconBusy(false);
      }
    }

    async function load() {
      const hours = document.getElementById('hours').value;
      const res = await fetch(`/api/readings?hours=${hours}`, { cache: 'no-store' });
      if (!res.ok) throw new Error(`API error: ${res.status}`);
      const data = await res.json();
      latestData = data;
      const state = data.state || {};

      document.getElementById('roomTemp').textContent = fmt(state.room_temp_c, '℃');
      document.getElementById('humidity').textContent = fmt(state.room_humidity_percent, '%');
      document.getElementById('outdoorTemp').textContent = fmt(state.outdoor_temp_c, '℃');
      document.getElementById('outdoorHumidity').textContent = fmt(state.outdoor_humidity_percent, '%');
      document.getElementById('airconTemp').textContent = fmt(state.aircon_temperature, '℃');
      document.getElementById('airconMode').textContent = modeLabel(state.aircon_operation_mode);
      document.getElementById('profile').textContent = state.profile || '--';
      document.getElementById('updatedAt').textContent = state.last_evaluated_at ? `最終更新: ${new Date(state.last_evaluated_at).toLocaleString()}` : '';
      document.getElementById('error').textContent = state.last_error ? `エラー: ${state.last_error}` : '';
      if (!document.getElementById('roomLower').value || !document.getElementById('roomUpper').value) {
        setBoundsInputs(data.config || {});
      }
      renderCharts(data);
    }

    document.getElementById('applyAircon').addEventListener('click', () => {
      postAircon({
        operation_mode: document.getElementById('operationMode').value,
        temperature: document.getElementById('temperature').value,
        air_volume: document.getElementById('airVolume').value,
      });
    });
    document.getElementById('powerOffAircon').addEventListener('click', () => {
      if (confirm('エアコンを停止しますか？')) postAircon({ button: 'power-off' });
    });
    document.getElementById('saveBounds').addEventListener('click', async () => {
      const lower = Number(document.getElementById('roomLower').value);
      const upper = Number(document.getElementById('roomUpper').value);
      const humidityLower = Number(document.getElementById('humidityLower').value);
      const humidityUpper = Number(document.getElementById('humidityUpper').value);
      if (!Number.isFinite(lower) || !Number.isFinite(upper) || lower >= upper) {
        document.getElementById('error').textContent = '室温上下限は「下限 < 上限」になる数値で設定してください。';
        return;
      }
      if (!Number.isFinite(humidityLower) || !Number.isFinite(humidityUpper) || humidityLower >= humidityUpper) {
        document.getElementById('error').textContent = '室内湿度上下限は「下限 < 上限」になる数値で設定してください。';
        return;
      }
      try {
        const res = await fetch('/api/config', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            room_temp_lower_c: lower,
            room_temp_upper_c: upper,
            room_humidity_lower_percent: humidityLower,
            room_humidity_upper_percent: humidityUpper,
          }),
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok || !data.ok) throw new Error(data.error || `API error: ${res.status}`);
        document.getElementById('error').textContent = '';
        if (latestData) {
          latestData.config = data.config;
          renderCharts(latestData);
        }
      } catch (err) {
        document.getElementById('error').textContent = `上下限設定エラー: ${err.message}`;
      }
    });
    document.getElementById('reload').addEventListener('click', () => load().catch(err => document.getElementById('error').textContent = err.message));
    document.getElementById('hours').addEventListener('change', () => load().catch(err => document.getElementById('error').textContent = err.message));
    load().catch(err => document.getElementById('error').textContent = err.message);
    setInterval(() => load().catch(() => {}), 120000);
  </script>
</body>
</html>
"""


def _is_function_url_invoke(event: dict[str, Any]) -> bool:
    """Lambda Function URL（payload format v2）かどうか。"""
    rc = event.get("requestContext")
    if event.get("version") != "2.0" or not isinstance(rc, dict):
        return False
    http = rc.get("http")
    return isinstance(http, dict) and bool(http.get("method"))


def lambda_handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    if event.get("action") == "restart_aircon":
        result = handle_aircon_restart(event)
        return {"ok": True, **result}

    if _is_function_url_invoke(event):
        try:
            if not is_authorized_http_request(event):
                return unauthorized_response()
        except Exception as e:  # noqa: BLE001 - 認証設定不備も非公開にする
            print(f"Dashboard authentication failed: {e}")
            return unauthorized_response()

        path = event.get("rawPath") or "/"
        method = ((event.get("requestContext") or {}).get("http") or {}).get("method")
        if path == "/api/readings":
            return handle_readings_api(event)
        if path == "/api/status":
            return handle_http()
        if path == "/api/aircon" and method == "POST":
            return handle_aircon_control_api(event)
        if path == "/api/config" and method == "POST":
            return handle_config_api(event)
        return html_response(DASHBOARD_HTML)

    result = handle_schedule()
    return {"ok": True, **result}
