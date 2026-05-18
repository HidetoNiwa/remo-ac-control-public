"""自動制御ルールを書く場所。

このファイルだけを編集すれば、基本的な自動制御の挙動を変えられます。
`handler.py` は2分ごとに Nature Remo / Open-Meteo から値を取り、このファイルの
`next_profile()` と `profile_to_aircon_form()` を呼びます。

大まかな流れ:
1. `next_profile()` で HOT / MILD / COLD のどれにするか決める
2. `profile_to_aircon_form()` で Nature Remo に送るエアコン設定へ変換する

注意:
- `operation_mode="auto"` はこのエアコンでは Nature API エラーになるため使いません。
- このファイルでは AWS や Nature API を直接呼びません。判定ロジックだけを書きます。
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any


VALID_PROFILES = ("HOT", "MILD", "COLD")

# このエアコンで Nature API が受け付けない運転モード。
# エラー例: This air conditioner does not support auto mode
UNSUPPORTED_OPERATION_MODES = {"auto"}
MIN_TEMP_C = 16
MAX_TEMP_C = 30
TEMP_ADJUST_INTERVAL = timedelta(minutes=5)


def _float(env: Mapping[str, str], name: str, default: float) -> float:
    raw = env.get(name)
    if raw is None or raw == "":
        return default
    return float(raw)


def _number(value: Any) -> float | None:
    if value in (None, ""):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _last_adjusted_recently(state: Mapping[str, Any], now: datetime) -> bool:
    raw = state.get("last_temperature_adjusted_at")
    if not isinstance(raw, str) or not raw:
        return False
    try:
        last = datetime.fromisoformat(raw)
    except ValueError:
        return False
    return now - last < TEMP_ADJUST_INTERVAL


def _aircon_form(mode: str, temperature: int, air_volume: str | None) -> dict[str, str]:
    if mode in UNSUPPORTED_OPERATION_MODES:
        mode = "cool"
    temperature = max(MIN_TEMP_C, min(MAX_TEMP_C, temperature))
    return {
        "operation_mode": mode,
        "temperature": str(temperature),
        "air_volume": air_volume or "auto",
        "button": "",
    }


def next_profile(outdoor_c: float, current: str | None, env: Mapping[str, str] = os.environ) -> str:
    """次に使う制御プロファイルを決める。

    引数:
    - outdoor_c: Open-Meteo から取得した外気温（℃）
    - current: 前回のプロファイル。通常は "HOT" / "MILD" / "COLD"
    - env: Lambda 環境変数。テストやカスタム時に差し替え可能

    戻り値:
    - 必ず "HOT" / "MILD" / "COLD" のどれかを返してください。

    編集例:
    - 外気温ではなく時間帯で切り替えたい場合は、この関数内で条件を書き換える
    - しきい値を変えたいだけなら `template.yaml` の HOT_ENTER_C などを変更する
    """
    # --- ここから下が現在の自動制御ロジックです -------------------------
    # HOT: 暑い日向け、MILD: 中間、COLD: 寒い日向け、という3段階で制御します。
    #
    # ヒステリシス:
    #   例: HOT に入る温度を 28℃、HOT から戻る温度を 26℃ にすることで、
    #   27℃付近で HOT/MILD が頻繁に切り替わらないようにしています。
    hot_enter = _float(env, "HOT_ENTER_C", 28.0)
    hot_exit = _float(env, "HOT_EXIT_C", 26.0)
    cold_enter = _float(env, "COLD_ENTER_C", 15.0)
    cold_exit = _float(env, "COLD_EXIT_C", 17.0)

    # 不明な状態から始まった場合は MILD 扱いにします。
    if current not in VALID_PROFILES:
        current = "MILD"

    # すでに HOT のときは、外気温が十分下がるまで HOT を維持します。
    if current == "HOT":
        if outdoor_c <= hot_exit:
            return "MILD"
        return "HOT"

    # すでに COLD のときは、外気温が十分上がるまで COLD を維持します。
    if current == "COLD":
        if outdoor_c >= cold_exit:
            return "MILD"
        return "COLD"

    # MILD のときだけ、HOT / COLD に入るか判定します。
    if outdoor_c >= hot_enter:
        return "HOT"
    if outdoor_c <= cold_enter:
        return "COLD"
    return "MILD"


def profile_to_aircon_form(profile: str, env: Mapping[str, str] = os.environ) -> dict[str, str]:
    """制御プロファイルを Nature Remo に送るエアコン設定へ変換する。

    戻り値の例:
    {
        "operation_mode": "cool",  # cool / warm / dry / blow など
        "temperature": "25",       # 設定温度
        "air_volume": "auto",      # 風量
        "button": "",              # 通常操作では空文字
    }

    ここを書き換えると、HOT / MILD / COLD ごとの具体的な操作を自由に変更できます。
    しばらくは `template.yaml` の PROFILE_* 環境変数で調整するのが安全です。
    """
    if profile not in VALID_PROFILES:
        profile = "MILD"

    # --- 既定では template.yaml の PROFILE_* 環境変数から設定を読みます ---
    # 例:
    #   PROFILE_HOT_MODE=cool
    #   PROFILE_HOT_TEMP=26
    #   PROFILE_HOT_AIR_VOLUME=auto
    prefix = f"PROFILE_{profile}_"
    mode = env[prefix + "MODE"]

    # このエアコンは operation_mode=auto 非対応なので、誤って auto が設定されても cool に寄せます。
    if mode in UNSUPPORTED_OPERATION_MODES:
        mode = "cool"

    return {
        "operation_mode": mode,
        "temperature": str(env[prefix + "TEMP"]),
        "air_volume": env[prefix + "AIR_VOLUME"],
        "button": "",
    }


def decide_aircon_control(
    *,
    room: Mapping[str, Any] | None,
    aircon: Mapping[str, Any] | None,
    config: Mapping[str, Any],
    state: Mapping[str, Any],
    now: datetime,
) -> dict[str, Any] | None:
    """2分ごとの自動制御で、エアコンへ指示する内容を決める。

    戻り値:
    - 指示不要なら None
    - 指示が必要なら {"form": {...}, "reason": "..."} を返す

    実装しているルール:
    - 冷房中に室内湿度が上限を超えたら、除湿へ変更
    - 除湿中に室内湿度が下限を下回ったら、冷房へ変更
    - 室温が上限を超えている間、5分に1回、設定温度を1℃下げる
    - 室温が下限を下回っている間、5分に1回、設定温度を1℃上げる
    """
    if not room or not aircon:
        return None

    mode = aircon.get("aircon_operation_mode")
    temp = _number(aircon.get("aircon_temperature"))
    air_volume = str(aircon.get("aircon_air_volume") or "auto")
    room_temp = _number(room.get("room_temp_c"))
    room_humidity = _number(room.get("room_humidity_percent"))
    if not mode or temp is None:
        return None

    temp_int = int(round(temp))
    humidity_lower = _number(config.get("room_humidity_lower_percent"))
    humidity_upper = _number(config.get("room_humidity_upper_percent"))

    # 湿度制御: 冷房と除湿を切り替える。温度設定は現在値を維持します。
    if mode == "cool" and humidity_upper is not None and room_humidity is not None and room_humidity > humidity_upper:
        return {
            "form": _aircon_form("dry", temp_int, air_volume),
            "reason": "humidity_high_switch_to_dry",
        }

    if mode == "dry" and humidity_lower is not None and room_humidity is not None and room_humidity < humidity_lower:
        return {
            "form": _aircon_form("cool", temp_int, air_volume),
            "reason": "humidity_low_switch_to_cool",
        }

    # 温度制御: 上下限を超えている間、5分に1回だけ設定温度を1℃動かします。
    if _last_adjusted_recently(state, now):
        return None

    temp_lower = _number(config.get("room_temp_lower_c"))
    temp_upper = _number(config.get("room_temp_upper_c"))
    if room_temp is None:
        return None

    if temp_upper is not None and room_temp > temp_upper and temp_int > MIN_TEMP_C:
        return {
            "form": _aircon_form(str(mode), temp_int - 1, air_volume),
            "reason": "room_temp_high_lower_setpoint",
            "temperature_adjusted": True,
        }

    if temp_lower is not None and room_temp < temp_lower and temp_int < MAX_TEMP_C:
        return {
            "form": _aircon_form(str(mode), temp_int + 1, air_volume),
            "reason": "room_temp_low_raise_setpoint",
            "temperature_adjusted": True,
        }

    return None
