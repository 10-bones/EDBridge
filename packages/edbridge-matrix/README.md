# ED-Bridge Matrix Connector Pack (`edbridge-matrix`)

Standalone Bridge Pack providing the **`matrix.room`** destination sink for [ED-Bridge](https://github.com/10-bones/EDBridge) without modifying Pure Core.

## Highlights

- **Zero extra dependencies**: uses ED-Bridge's existing `aiohttp` client and talks directly to the open Matrix Client-Server API (`/_matrix/client/v3`).
- **Live-updating cards (`m.replace`)**: supports `post_mode: update_or_create` with `update_key` to edit an existing Matrix room message in place rather than spamming new alerts.
- **Rich HTML + plain-text fallback**: renders portable CommonMark safely (`org.matrix.custom.html`) alongside a clean plain-text `body`.
- **Self-hosted & local-dev friendly**: works with lightweight local homeservers like **Conduit** (Apache 2.0, Rust), **Synapse**, or any public/federated Matrix server.
- **No branding overrides**: installs cleanly alongside Elite Dangerous, DevOps, or any other domain pack.

## Installation

```bash
pip install -e ./packages/edbridge-matrix
```

Or package as a signed `.ebpack` archive and install through **Web Studio -> Packs & Clients**.

## Configuration Example

```yaml
app:
  network:
    allow_private_networks: true  # required only for localhost / LAN homeservers

destinations:
  ops_matrix:
    plugin: matrix.room
    settings:
      homeserver_url: "http://127.0.0.1:6167"
      room_id: "!roomid:localhost"
      access_token: "${MATRIX_ACCESS_TOKEN}"
      msgtype: "m.notice"  # or "m.text"
```

Set `post_mode: update_or_create` and `update_key` on any report template or route to update the same Matrix message in place on subsequent runs.
