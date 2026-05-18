# Security Policy

## Secrets

Do not commit any of the following values:

- Nature API tokens
- Nature Remo `appliance_id`
- Dashboard usernames or passwords
- AWS account IDs, access keys, session tokens, or private keys
- Personal domain names or certificate ARNs

Runtime secrets should be stored in AWS Secrets Manager. Local files such as `.env`, `.deploy/`, `.aws-sam/`, and log files are ignored by Git.

## If a Secret Is Exposed

1. Revoke or rotate the exposed credential immediately.
2. Update the value in AWS Secrets Manager.
3. Audit recent dashboard and AWS activity.
4. Remove the secret from Git history before making the repository public.

## Dashboard Exposure

The dashboard can control a real air conditioner. Keep Basic authentication enabled, use a strong password, and avoid publishing deployment-specific URLs or custom domains unless you intend them to be public entry points.
