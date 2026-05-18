# Configuration Guide

This project is designed to be safe to publish. Deployment-specific values are provided through AWS SAM parameters and AWS Secrets Manager instead of being hard-coded in the repository.

## SAM Parameters

Set these during `sam deploy --guided`, or pass them with `--parameter-overrides`.

| Parameter | Default | Description |
|---|---:|---|
| `LocationLabel` | `Osaka City Hall` | Label shown on the dashboard for the Open-Meteo location. |
| `Latitude` | `34.6937` | Latitude used for Open-Meteo current weather. The default is near Osaka City Hall. |
| `Longitude` | `135.5023` | Longitude used for Open-Meteo current weather. The default is near Osaka City Hall. |
| `Timezone` | `Asia/Tokyo` | Timezone passed to Open-Meteo. |
| `DashboardCustomDomainName` | empty | Optional API Gateway custom domain. Leave empty to skip custom domain resources. |
| `DashboardCertificateArn` | empty | ACM certificate ARN for the custom domain. Required only when `DashboardCustomDomainName` is set. |

Example:

```bash
sam deploy --guided
```

Example with overrides:

```bash
sam deploy \
  --parameter-overrides \
  LocationLabel="Osaka City Hall" \
  Latitude="34.6937" \
  Longitude="135.5023" \
  Timezone="Asia/Tokyo"
```

## Secrets Manager

After deployment, update the secret shown in the stack output `NatureSecretArn`.

```json
{
  "nature_token": "REPLACE_WITH_NATURE_TOKEN",
  "appliance_id": "REPLACE_WITH_APPLIANCE_ID",
  "dashboard_username": "admin",
  "dashboard_password": "REPLACE_WITH_STRONG_PASSWORD"
}
```

Do not commit real values to Git.

## Custom Domain

By default, the stack does not create custom domain resources.

To enable a custom domain:

1. Create or import an ACM certificate in the same AWS region as the stack.
2. Set `DashboardCustomDomainName` to your domain name.
3. Set `DashboardCertificateArn` to the certificate ARN.
4. After deployment, point your DNS record to the `CustomDomainDnsTarget` output.

## Automation Defaults

The default schedules are in UTC because EventBridge cron expressions use UTC:

- `cron(2 0 * * ? *)` = 09:02 JST
- `cron(2 3 * * ? *)` = 12:02 JST
- `cron(2 9 * * ? *)` = 18:02 JST

Adjust `template.yaml` if you deploy in a different timezone or want different restart times.
