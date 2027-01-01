# Local Development Destination Stack (Matrix Conduit + Gotify)

Use [`docker-compose.dev.yml`](../docker-compose.dev.yml) to spin up two lightweight, zero-cloud, localhost-only destination servers for testing ED-Bridge deliveries and live-editing cards (`m.replace`) without external accounts or webhooks:

| Service | Container | Local URL | Purpose | License |
| :--- | :--- | :--- | :--- | :--- |
| **Matrix Conduit** | `edbridge-dev-conduit` | `http://127.0.0.1:6167` | Self-hosted Matrix homeserver (`matrix.room` + `m.replace` live edits, federation disabled) | Apache 2.0 |
| **Gotify** | `edbridge-dev-gotify` | `http://127.0.0.1:8080` | Web UI + Markdown push notifications (`gotify.push`) | MIT |

## 1. Start the Local Stack

```bash
docker compose -f docker-compose.dev.yml up -d
```

Both containers bind strictly to `127.0.0.1` and store state in named Docker volumes (`conduit_dev_data`, `gotify_dev_data`).

## 2. Install the Matrix Bridge Pack (Optional)

`gotify.push` is built into Pure Core. To enable `matrix.room`, install the standalone Matrix Bridge Pack:

```bash
pip install --no-deps -e ./packages/edbridge-matrix
```

(Or install the signed `edbridge-matrix.ebpack` release archive in **Web Studio → Packs & Clients**.)

## 3. Bootstrap Dev Accounts, Room & Tokens

Run the stdlib-only bootstrapper to register a local Matrix user + room and create a Gotify application automatically:

```bash
python scripts/dev_bootstrap_local.py
```

It prints ready-to-paste `config.yaml` snippets (note: `allow_private_networks` defaults to `true` in `auth_mode: local`, and must be set explicitly in `auth_mode: remote` before sending to `127.0.0.1`).

- **View Gotify notifications:** open `http://127.0.0.1:8080` in your browser (`admin` / `edbridge-dev`).
- **View Matrix room & live edits:** connect any Matrix client (e.g. Element Desktop / Cinny) to homeserver `http://127.0.0.1:6167` as `edbridge_dev` / `edbridge-dev-pass`, or inspect room messages directly via the Client-Server API.

## 4. Stop & Reset

```bash
# Stop containers (keep volumes)
docker compose -f docker-compose.dev.yml down

# Stop containers and wipe all dev data
docker compose -f docker-compose.dev.yml down -v
```
