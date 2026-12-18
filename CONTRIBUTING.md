# Contributing to ED-Bridge

Thank you for your interest in contributing to **ED-Bridge**! This project is released under the [MIT License](LICENSE).

## Development Setup

### Backend (Python 3.11+)
```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e ".[dev]"
pytest -v
ruff check src tests scripts edmc_plugin
```

### Web Studio Frontend (Node.js 20+)
```powershell
cd web
npm install
npm run dev      # Vite dev server proxying /api -> http://127.0.0.1:8765
npm run build    # Compiles into src/edbridge/interfaces/http/static/
```

## Writing a Plugin
1. Create a subclass of `BridgePlugin` (`src/edbridge/core/interfaces.py`).
2. Define a `PluginManifest` (`src/edbridge/core/manifest.py`) declaring your `plugin_id`, `name`, `version`, `license`, `description`, `required_permissions`, `optional_permissions`, `provides`, and `requires`.
3. Implement `config_schemas()` using JSON Schema so the Web Studio renders configuration forms automatically.
4. Emit Core Traits (`ActorTrait`, `LocationTrait`, `QuantityTrait`, `InventoryTrait`, `ProgressTrait`, `StatusTrait`, `TickTrait`) from `src/edbridge/core/schema.py` and register your subtypes in `TypeRegistry` so universal Report Templates work out of the box.
5. Distribute via Python `entry_points` (`edbridge.plugins`) **or** as a drop-in folder `<name>/plugin.py` inside the user's `plugins/` directory (works with standalone `edbridge.exe` and Docker).

## Code Style & PRs
* Keep `src/edbridge/core/` strictly game- and destination-agnostic.
* Run `pytest` and `ruff check` before opening a pull request.
* Add tests for new plugins, routes, or core behavior using mock HTTP servers (no live network calls in CI).
