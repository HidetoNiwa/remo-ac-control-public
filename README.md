# Nature Remo エアコン自動制御・ダッシュボード

Open-Meteo の指定座標の外気温・外気湿度と、Nature Remo の室温・室内湿度・エアコン設定を **2分ごと** に取得します。既定の外気情報地点は大阪市役所（大阪府大阪市北区中之島1丁目3-20）付近です。

取得データは DynamoDB に保存し、Basic 認証付きダッシュボードでグラフ表示します。Nature Remo のエアコン 1 台に対して、湿度・室温の上下限に基づく自動制御と、画面からの手動操作も行えます。

## 事前準備

- AWS CLI、AWS SAM CLI をインストール
- Nature のトークン: https://home.nature.global/ （開発者向けトークン）
- `appliance_id`: `curl -s -H "Authorization: Bearer <TOKEN>" https://api.nature.global/1/appliances` の JSON から対象エアコンの `id`

### appliance_id の確認

Nature API の接続確認と対象エアコンの `appliance_id` 確認には、読み取り専用の確認スクリプトを使えます。

```powershell
python scripts/check_nature_appliances.py --secret-id <NatureSecretArn>
```

`NATURE_TOKEN` 環境変数を使う場合:

```powershell
$env:NATURE_TOKEN = "<Nature API token>"
python scripts/check_nature_appliances.py
```

出力の `Air conditioner candidates` に表示される `appliance_id` を Secrets Manager の `appliance_id` に設定してください。

## デプロイ

```bash
cd remo-ac-control
sam build
sam deploy --guided
```

`sam deploy --guided` では、必要に応じて以下のパラメータを変更してください。

- `LocationLabel` ... ダッシュボードに表示する地点名
- `Latitude` / `Longitude` ... Open-Meteo で使う緯度経度
- `Timezone` ... Open-Meteo のタイムゾーン
- `DashboardCustomDomainName` ... 任意のカスタムドメイン。使わない場合は空文字
- `DashboardCertificateArn` ... カスタムドメイン用 ACM 証明書 ARN。カスタムドメインを使う場合のみ指定

パラメータの詳しい使い方は `CONFIGURATION.md` を参照してください。

初回デプロイ後、**Secrets Manager** に作成されたシークレット（スタックの出力 `NatureSecretArn`）を開き、値を次の形式で保存してください。

```json
{
  "nature_token": "実際のトークン",
  "appliance_id": "実際のAppliance ID",
  "dashboard_username": "ダッシュボードのユーザー名",
  "dashboard_password": "ダッシュボードのパスワード"
}
```

## ダッシュボード

デプロイ出力の `StatusFunctionUrl` またはカスタムドメインをブラウザで開くと、Basic 認証後にダッシュボードを表示します。

- `/` ... グラフ付きWebページ
- `/api/readings?hours=3` ... グラフ用JSON
- `/api/status` ... 直近の制御状態JSON
- `/api/aircon` ... 画面操作用のエアコン操作API
- `/api/config` ... 画面操作用の上下限設定API

表示期間は `1時間` / `3時間` / `6時間` / `24時間` / `7日` / `30日` から選べます。既定は `3時間` です。

グラフ:

- 室温・設定温度
- 外気温
- 室内湿度
- 外気湿度
- 露点温度（室内・外気）

画面から変更できる設定:

- エアコン運転モード、設定温度、風量、停止
- 室温上下限
- 室内湿度上下限

履歴は DynamoDB TTL により `HISTORY_RETENTION_DAYS`（既定: `1095` 日、約3年）で自動削除されます。

## 自動制御

自動制御ロジックは `src/auto_control.py` に分離しています。制御を自分で変更したい場合は、主にこのファイルを編集してください。

現在の実装:

- 冷房運転中に室内湿度が上限を超えたら、除湿モードへ変更
- 除湿運転中に室内湿度が下限を下回ったら、冷房モードへ変更
- 室温が上限を超えている間、5分に1回、設定温度を1℃下げる
- 室温が下限を下回っている間、5分に1回、設定温度を1℃上げる
- 9:02、12:02、18:02 JST に現在の運転モード・設定温度・風量を取得し、同じ内容を再指示

このエアコンは `operation_mode=auto` 非対応のため、自動制御・手動操作ともに運転モードの `auto` は送らないようにしています。風量の `auto` は使用します。

### 主な環境変数

`template.yaml` の `ControlFunction` 環境変数:

| 変数 | 既定 | 意味 |
|------|------|------|
| `ROOM_TEMP_LOWER_C` | 20 | 室温下限。下回ると設定温度を上げる |
| `ROOM_TEMP_UPPER_C` | 28 | 室温上限。超えると設定温度を下げる |
| `ROOM_HUMIDITY_LOWER_PERCENT` | 40 | 室内湿度下限。除湿中に下回ると冷房へ戻す |
| `ROOM_HUMIDITY_UPPER_PERCENT` | 60 | 室内湿度上限。冷房中に超えると除湿へ切り替える |
| `PROFILE_*` | — | フォールバック用の HOT / MILD / COLD 設定 |
| `HISTORY_RETENTION_DAYS` | 1095 | DynamoDB 履歴保持日数 |

室温・湿度の上下限はダッシュボードからも変更でき、DynamoDB の状態に保存されます。

## スケジュール

- `rate(2 minutes)` ... センサー値取得、履歴保存、自動制御
- `cron(2 0 * * ? *)` ... 9:02 JST に現在設定を再指示
- `cron(2 3 * * ? *)` ... 12:02 JST に現在設定を再指示
- `cron(2 9 * * ? *)` ... 18:02 JST に現在設定を再指示

## Open-Meteo の利用条件

API の利用条件・クレジットは https://open-meteo.com/en/license を確認してください。

## 公開リポジトリとして扱うときの注意

- Nature API トークン、`appliance_id`、ダッシュボードパスワードは Secrets Manager に保存し、Git にはコミットしないでください。
- `template.yaml` のカスタムドメインと ACM 証明書 ARN はパラメータ化されています。個人のドメインや AWS アカウントIDを直接書き込まないでください。
- ダッシュボードは Basic 認証で保護していますが、実エアコン操作につながるため、強いパスワードを設定してください。
- `.deploy/`、`.aws-sam/`、`.env`、ログファイルは `.gitignore` で除外しています。
