# Tiered Security Profiles & Open-Source Security Integrations

ED-Bridge supports a broad spectrum of operators—from single-user desktop setups to hardened production hosts monitored by Prometheus, Grafana, Fail2ban, Loki, Wazuh, and reverse-proxy SSO.

All advanced security features are **transparent presets over standard `config.yaml` knobs** and **opt-in integrations with zero mandatory external dependencies**.

---

## 1. Tiered Security Profiles (`personal` / `shared` / `hardened`)

Switch tiers in one click under **Web Studio → Configuration → Security & Network → Security Profile Presets**, or via CLI:

```bash
# Inspect active tier and all presets
edbridge security-profile show --config config.yaml

# Apply a tier (add --keep-auth-mode if you haven't created an admin user yet)
edbridge security-profile apply shared --config config.yaml
edbridge security-profile apply hardened --config config.yaml
```

| Setting | `personal` (Local Dev) | `shared` (Team / Homelab) | `hardened` (Production) |
| :--- | :---: | :---: | :---: |
| `interfaces.http.auth_mode` | `local` | `remote` | `remote` |
| `require_tls_for_remote_ingest` | `false` | `true` | `true` |
| `app.plugin_trust_mode` | `warn` | `warn` | **`strict`** (Ed25519 required) |
| `ai.skill_trust_mode` | `verified` | `verified` | `verified` |
| `app.require_signed_bus` | `true` | `true` | `true` |
| `app.network.allow_private_networks` | `true` | `false` | `false` |
| `app.network.require_https_for_remote` | `false` | `true` | `true` |
| `app.security_audit_log_path` | off | off | **`data/security-audit.jsonl`** |
| `interfaces.http.metrics_enabled` | `false` | `false` | **`true`** |

Every setting remains individually editable afterward (the active badge displays `custom` whenever you customize beyond a preset).

---

## 2. Prometheus & Grafana (`/metrics`)

Enable in `config.yaml` (or via **Security & Network → Open-Source Security & Monitoring Integrations**):

```yaml
interfaces:
  http:
    metrics_enabled: true
    metrics_token: "${file:/run/secrets/edbridge_metrics_token}" # or ${EDBRIDGE_METRICS_TOKEN}
```

`/metrics` returns `404` when disabled and requires either the dedicated `metrics_token` Bearer header or an authenticated **Admin** session/API token.

### Prometheus `scrape_configs` Example

```yaml
scrape_configs:
  - job_name: edbridge
    scheme: https
    metrics_path: /metrics
    authorization:
      type: Bearer
      credentials_file: /run/secrets/edbridge_metrics_token
    static_configs:
      - targets: ["bridge.example.org"]
```

Key exported series:
- `edbridge_info{version,auth_mode,security_profile}`
- `edbridge_up`, `edbridge_uptime_seconds`, `edbridge_plugins_loaded`, `edbridge_packs_loaded`, `edbridge_sse_clients_connected`
- `edbridge_outbox_items{status="pending|dead_letter|uncertain"}`
- `edbridge_deliveries_sent_total{outcome="delivered|failed|uncertain"}`
- `edbridge_security_events_total{event,outcome}`

---

## 3. Structured JSONL Security Audit Log (Fail2ban, Loki, Wazuh)

```yaml
app:
  security_audit_log_path: "data/security-audit.jsonl"
```

Every line is secret-scrubbed JSONL (`0600` atomic creation, `O_NOFOLLOW` symlink protection, non-blocking background writer thread):

```json
{"ts":"2027-01-01T19:00:00+00:00","event":"auth.login_failed","outcome":"failure","actor":"admin","role":"","remote_ip":"203.0.113.42","target":""}
```

When ED-Bridge runs behind a reverse proxy listed in `interfaces.http.trusted_proxies`, `remote_ip` automatically resolves the real client IP from `X-Forwarded-For` (walking right-to-left past trusted proxy hops) so Fail2ban bans the attacker rather than your proxy.

> **Path Confinement:** When configured through Web Studio / HTTP API, `security_audit_log_path` must be a relative `.jsonl` or `.log` path inside ED-Bridge's config/data directory (no absolute paths, `..`, or symlinks).

Emitted events include `auth.login_success`, `auth.login_failed`, `auth.logout`, `auth.proxy_sso_denied`, `user.created`, `security.profile_applied`, `security.policy_updated`, `security.key_trusted`, `security.key_revoked`, `pack.installed`, `pack.rolled_back`, `pack.uninstalled`, `delivery.reconciled`, and `metrics.unauthorized`.

### Fail2ban Filter Example (`/etc/fail2ban/filter.d/edbridge.conf`)

```ini
[Definition]
failregex = ^\{.*"event":"(auth\.login_failed|auth\.proxy_sso_denied|metrics\.unauthorized)".*"remote_ip":"<HOST>".*\}$
ignoreregex =
```

---

## 4. Trusted Reverse-Proxy SSO (Authelia, Authentik, Traefik, Caddy)

Delegate authentication to your reverse proxy's forward-auth middleware:

```yaml
interfaces:
  http:
    auth_mode: remote
    trusted_proxies:
      - "127.0.0.1/32"
      - "172.18.0.0/16" # Docker reverse-proxy network CIDR
    trusted_proxy_auth_enabled: true
    trusted_proxy_user_header: "Remote-User"
    trusted_proxy_groups_header: "Remote-Groups"
    trusted_proxy_admin_groups: ["edbridge-admins"]
    trusted_proxy_operator_groups: ["edbridge-ops"]
    trusted_proxy_default_role: "none" # fail-closed unless matched by group or local user
```

> **Fail-Closed Guarantee:** Proxy identity headers are **strictly ignored** unless `trusted_proxy_auth_enabled: true`, `trusted_proxies` is non-empty, AND the TCP peer IP matches a CIDR in `trusted_proxies`. Requests arriving via a configured SSO proxy never fall through to `local` admin if SSO headers are missing or denied, and disabled local DB users are always rejected regardless of proxy groups.
>
> **Reverse Proxy Requirement:** Your reverse proxy (Authelia, Authentik, Traefik, Caddy, Nginx) **must strip or overwrite any client-supplied `Remote-User` and `Remote-Groups` headers** before forwarding to ED-Bridge.

---

## 5. File-Backed Secret References (`${file:...}`)

In addition to `${ENV_VAR}` and `${ENV_VAR:-default}`, `config.yaml` supports file-backed secrets for Docker Secrets, Kubernetes Secret mounts, Vault Agent, SOPS, and systemd `LoadCredential`:

```yaml
destinations:
  ops_discord:
    plugin: discord.webhook
    settings:
      webhook_url: "${file:/run/secrets/discord_webhook_url}"
```

- **Secret-Field Only:** `${file:...}` is permitted strictly in secret configuration fields (`webhook_url`, `api_token`, `metrics_token`, `bot_token`, `access_token`, `password`, sensitive HTTP headers, etc.) and rejected in public/non-secret fields like `app.branding` or templates.
- **Directory Confinement:** By default, secret files must reside inside `/run/secrets` or `$CREDENTIALS_DIRECTORY`. To allow custom secret mount directories (e.g. a Kubernetes or Windows secret folder), set the OS environment variable `EDBRIDGE_SECRET_DIRS` (colon-separated on Linux/macOS, semicolon-separated on Windows).
- Trailing `\r`/`\n` characters are automatically stripped, secret files are capped at 64 KiB (bounded read), directories are rejected, and `${file:/path:-fallback}` defaults are supported.
