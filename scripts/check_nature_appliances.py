"""List Nature Remo appliances and identify air conditioner appliance IDs.

This script is read-only. It calls Nature Cloud API endpoints to show devices,
sensor values, appliances, and current air conditioner settings without changing
any appliance state.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from typing import Any


NATURE_API_BASE = "https://api.nature.global/1"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Nature Remo の appliances 一覧を表示して appliance_id を確認します。"
    )
    token_group = parser.add_mutually_exclusive_group()
    token_group.add_argument(
        "--token",
        help="Nature API token. Shell history に残るため、通常は NATURE_TOKEN か --secret-id を使ってください。",
    )
    token_group.add_argument(
        "--secret-id",
        help="Secrets Manager secret id/ARN. JSON の nature_token と appliance_id を読みます。",
    )
    parser.add_argument(
        "--region",
        default=os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION") or "ap-northeast-1",
        help="Secrets Manager を読む AWS リージョン。既定: ap-northeast-1",
    )
    parser.add_argument(
        "--token-env",
        default="NATURE_TOKEN",
        help="Nature API token を読む環境変数名。既定: NATURE_TOKEN",
    )
    parser.add_argument(
        "--check-id",
        help="指定した appliance_id が appliances に含まれるか確認します。",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="人間向け表示ではなく、API レスポンス由来の要約 JSON を出力します。",
    )
    return parser.parse_args()


def load_secret(secret_id: str, region: str) -> dict[str, Any]:
    command = [
        "aws",
        "secretsmanager",
        "get-secret-value",
        "--secret-id",
        secret_id,
        "--region",
        region,
        "--query",
        "SecretString",
        "--output",
        "text",
    ]
    try:
        result = subprocess.run(command, check=True, capture_output=True, text=True)
    except FileNotFoundError as exc:
        raise RuntimeError("aws CLI が見つかりません。--token-env または --token を使ってください。") from exc
    except subprocess.CalledProcessError as exc:
        message = (exc.stderr or exc.stdout or "").strip()
        raise RuntimeError(f"Secrets Manager の読み取りに失敗しました: {message}") from exc

    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError("SecretString が JSON ではありません。") from exc


def resolve_token(args: argparse.Namespace) -> tuple[str, str | None]:
    configured_appliance_id: str | None = None
    if args.secret_id:
        secret = load_secret(args.secret_id, args.region)
        token = str(secret.get("nature_token") or "").strip()
        configured_appliance_id = str(secret.get("appliance_id") or "").strip() or None
    elif args.token:
        token = args.token.strip()
    else:
        token = os.environ.get(args.token_env, "").strip()

    if not token:
        raise RuntimeError(
            f"Nature API token が見つかりません。{args.token_env} 環境変数か --secret-id を指定してください。"
        )
    if not token.isascii():
        raise RuntimeError("Nature API token に非 ASCII 文字が含まれています。プレースホルダーのままの可能性があります。")
    return token, configured_appliance_id


def get_json(path: str, token: str) -> Any:
    request = urllib.request.Request(
        f"{NATURE_API_BASE}{path}",
        headers={"Authorization": f"Bearer {token}"},
    )
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Nature API {path} failed: HTTP {exc.code}: {body}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Nature API {path} failed: {exc.reason}") from exc


def summarize_device(device: dict[str, Any]) -> dict[str, Any]:
    events = device.get("newest_events") or {}
    return {
        "id": device.get("id"),
        "name": device.get("name"),
        "temperature": (events.get("te") or {}).get("val"),
        "humidity": (events.get("hu") or {}).get("val"),
    }


def summarize_appliance(appliance: dict[str, Any], configured_id: str | None, check_id: str | None) -> dict[str, Any]:
    appliance_id = appliance.get("id")
    aircon = appliance.get("aircon") or {}
    settings = appliance.get("settings") or {}
    return {
        "id": appliance_id,
        "name": appliance.get("nickname") or appliance.get("name"),
        "type": appliance.get("type"),
        "model": aircon.get("model"),
        "current_settings": {
            "operation_mode": settings.get("mode") or settings.get("operation_mode"),
            "temperature": settings.get("temp") or settings.get("temperature"),
            "air_volume": settings.get("vol") or settings.get("air_volume"),
            "button": settings.get("button"),
        },
        "matches_secret_appliance_id": bool(configured_id and appliance_id == configured_id),
        "matches_check_id": bool(check_id and appliance_id == check_id),
    }


def print_human(devices: list[dict[str, Any]], appliances: list[dict[str, Any]], configured_id: str | None) -> None:
    print("Nature Remo devices:")
    if not devices:
        print("  (none)")
    for device in devices:
        print(
            "  - {name} ({id}) temp={temperature}C humidity={humidity}%".format(
                name=device.get("name") or "(no name)",
                id=device.get("id") or "(no id)",
                temperature=device.get("temperature") if device.get("temperature") is not None else "-",
                humidity=device.get("humidity") if device.get("humidity") is not None else "-",
            )
        )

    print()
    print("Nature Remo appliances:")
    if not appliances:
        print("  (none)")
    for appliance in appliances:
        markers = []
        if appliance["matches_secret_appliance_id"]:
            markers.append("SECRET")
        if appliance["matches_check_id"]:
            markers.append("CHECK")
        marker_text = f" [{' '.join(markers)}]" if markers else ""
        settings = appliance["current_settings"]
        print(f"  - {appliance.get('name') or '(no name)'}{marker_text}")
        print(f"      id: {appliance.get('id')}")
        print(f"      type: {appliance.get('type')}")
        print(f"      model: {appliance.get('model') or '-'}")
        print(
            "      current: mode={mode} temp={temp} air_volume={vol} button={button}".format(
                mode=settings.get("operation_mode") or "-",
                temp=settings.get("temperature") or "-",
                vol=settings.get("air_volume") or "-",
                button=settings.get("button") or "-",
            )
        )

    aircons = [appliance for appliance in appliances if appliance.get("type") == "AC"]
    print()
    print(f"Air conditioner candidates: {len(aircons)}")
    for appliance in aircons:
        print(f"  appliance_id: {appliance.get('id')}  name: {appliance.get('name') or '(no name)'}")

    if configured_id and not any(appliance["matches_secret_appliance_id"] for appliance in appliances):
        print()
        print(f"WARNING: Secret の appliance_id は appliances 一覧に見つかりませんでした: {configured_id}")


def main() -> int:
    args = parse_args()
    try:
        token, configured_id = resolve_token(args)
        check_id = args.check_id or configured_id
        devices = [summarize_device(device) for device in get_json("/devices", token)]
        appliances = [
            summarize_appliance(appliance, configured_id, check_id)
            for appliance in get_json("/appliances", token)
        ]

        if args.json:
            print(
                json.dumps(
                    {
                        "devices": devices,
                        "appliances": appliances,
                        "aircon_appliance_ids": [
                            {"id": appliance["id"], "name": appliance["name"]}
                            for appliance in appliances
                            if appliance.get("type") == "AC"
                        ],
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            print_human(devices, appliances, configured_id)
    except RuntimeError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
