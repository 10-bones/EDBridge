# Contributing to ED-Bridge

Thank you for your interest in contributing to **ED-Bridge**! This project is released under the [MIT License](LICENSE).

## Development Setup

### Backend (Python 3.11+)
```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e ".[dev]"
pytest -q
ruff check src tests scripts edmc_plugin packages
edbridge verify-plugin --all-builtins --strict
```

### Web Studio Frontend (Node.js 20+)
```powershell
cd web
npm install
npm test         # Vitest unit tests
npm run dev      # Vite dev server proxying /api -> http://127.0.0.1:8765
npm run build    # Compiles into src/edbridge/interfaces/http/static/
```

## Writing a Plugin
See [docs/plugin_sdk.md](docs/plugin_sdk.md) for the complete SDK reference.

1. Scaffold a compliant plugin package + drop-in folder:
   ```powershell
   edbridge new-plugin my_plugin --kind full
   ```
2. Import **only** from the public **`edbridge.sdk`** surface (`SimplePlugin` or `BridgePlugin`, `PluginManifest`, `DestinationFormatSpec`, `PluginStudioConfig`, `safe_request`, Core Traits, etc.) — never from internal `edbridge.core.*` modules.
3. Declare `DestinationFormatSpec` for every `EventSink` capability so the Web Studio Report Builder can enforce character limits and live previews automatically.
4. Declare optional `studio=PluginStudioConfig(...)` metadata (setup fields, Studio tabs, starter presets, target helpers) instead of modifying core Web Studio components.
5. Verify your plugin strictly before opening a PR:
   ```powershell
   edbridge verify-plugin plugins/my_plugin/plugin.py --strict
   ```

## Code Style & PRs
* Keep `src/edbridge/core/`, `src/edbridge/interfaces/`, and core Web Studio views strictly game- and destination-agnostic (`tests/core/test_core_isolation.py` enforces this).
* Run `pytest`, `ruff check`, `edbridge verify-plugin --all-builtins --strict`, and `npm run build` (when touching `web/`) before opening a pull request.
* Add tests for new plugins, routes, or core behavior using mock HTTP servers (no live network calls in CI).
