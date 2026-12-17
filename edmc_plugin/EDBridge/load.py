"""ED-Bridge companion plugin for Elite Dangerous Market Connector (EDMC 5.8.0+).

Streams realtime in-game journal (and optional dashboard / Fleet Carrier CAPI)
events to an ED-Bridge server so recording and Discord postings are automated
during gameplay. Follows EDCD's PLUGINS.md specification.
"""

from __future__ import annotations

import contextlib
import logging
import os
import shlex
import subprocess
import sys
import tkinter as tk
from typing import Any

# Ensure local helper modules inside this plugin folder can be imported cleanly
_PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))
if _PLUGIN_DIR not in sys.path:
    sys.path.insert(0, _PLUGIN_DIR)

import myNotebook as nb  # noqa: E402
import plug  # noqa: E402
import timeout_session  # noqa: E402
from companion import SERVER_LIVE, CAPIData  # noqa: E402
from config import appname, appversion, config  # noqa: E402
from edbridge_sender import EventSender, SenderConfig, StatusSnapshot  # noqa: E402
from edbridge_spool import EventSpool, make_event_id  # noqa: E402
from monitor import monitor  # noqa: E402

VERSION = "0.1.0"
MIN_EDMC_VERSION = (5, 8, 0)
PLUGIN_NAME = os.path.basename(_PLUGIN_DIR)

logger = logging.getLogger(f"{appname}.{PLUGIN_NAME}")

DEFAULT_EVENTS = [
    "ColonisationContribution",
    "ColonisationConstructionDepot",
    "Docked",
    "Undocked",
    "FSDJump",
    "CarrierJump",
    "MarketBuy",
    "MarketSell",
    "Cargo",
]

# Config keys (all prefixed with edbridge_ to avoid collisions)
K_URL = "edbridge_url"
K_TOKEN = "edbridge_token"
K_ENABLED = "edbridge_enabled"
K_AUTO_RECORD = "edbridge_auto_record"
K_AUTO_POST = "edbridge_auto_post"
K_EVENTS = "edbridge_events"
K_DASHBOARD = "edbridge_dashboard"
K_CAPI_FC = "edbridge_capi_fc"
K_AUTOSTART = "edbridge_autostart_enabled"
K_AUTOSTART_CMD = "edbridge_autostart_cmd"
K_AUTOSTART_STOP = "edbridge_autostart_stop"
K_DEFAULT_ROUTE = "edbridge_default_route"

_spool: EventSpool | None = None
_sender: EventSender | None = None
_local_proc: subprocess.Popen[bytes] | None = None
_parent_widget: tk.Widget | None = None
_status_label: tk.Label | None = None
_toggle_btn: tk.Button | None = None
_last_flags: int | None = None
_edmc_version_str = "5.8.0"

# Prefs widget vars
_pref_vars: dict[str, tk.Variable] = {}


def _get_edmc_version() -> tuple[tuple[int, int, int], str]:
    ver = appversion() if callable(appversion) else appversion
    ver_str = str(ver)
    try:
        return (int(ver.major), int(ver.minor), int(ver.patch)), ver_str
    except AttributeError:
        parts = ver_str.split("-")[0].split(".")
        nums = tuple(int(p) for p in (parts + ["0", "0", "0"])[:3])
        return nums, ver_str  # type: ignore[return-value]


def _get_debug_url() -> str:
    try:
        from config import debug_senders
        from edmc_data import DEBUG_WEBSERVER_HOST, DEBUG_WEBSERVER_PORT

        if "edbridge" in debug_senders:
            return f"http://{DEBUG_WEBSERVER_HOST}:{DEBUG_WEBSERVER_PORT}/edbridge"
    except Exception:
        pass
    return ""


def _read_sender_config() -> SenderConfig:
    base_ua = getattr(config, "user_agent", f"{appname}/{_edmc_version_str}")
    return SenderConfig(
        url=config.get_str(K_URL) or "http://127.0.0.1:8765",
        token=config.get_str(K_TOKEN) or "",
        enabled=bool(config.get_bool(K_ENABLED, default=True)),
        auto_record=bool(config.get_bool(K_AUTO_RECORD, default=False)),
        auto_post=bool(config.get_bool(K_AUTO_POST, default=True)),
        plugin_version=VERSION,
        edmc_version=_edmc_version_str,
        user_agent=f"{base_ua} EDBridge/{VERSION}",
        debug_url=_get_debug_url(),
    )


def _get_allowlist() -> set[str]:
    saved = config.get_list(K_EVENTS)
    if saved:
        return {str(x).strip() for x in saved if str(x).strip()}
    return set(DEFAULT_EVENTS)


def _signal_ui_update(_: StatusSnapshot) -> None:
    if config.shutting_down or _parent_widget is None:
        return
    with contextlib.suppress(Exception):
        _parent_widget.event_generate("<<EDBridgeStatus>>", when="tail")


def _on_auth_error(message: str) -> None:
    if not config.shutting_down:
        plug.show_error(message)


def _refresh_status_label(_: Any = None) -> None:
    if _status_label is None or _sender is None or config.shutting_down:
        return
    cfg = _sender.get_config()
    st = _sender.status
    mode = "Paused" if not cfg.enabled else ("Auto" if cfg.auto_post else "Post Off")
    parts = [st.state, mode]
    if st.queued > 0:
        parts.append(f"{st.queued} queued")
    if st.detail:
        parts.append(st.detail)
    _status_label["text"] = " · ".join(parts)
    if st.is_error:
        _status_label["foreground"] = "red"
    elif not cfg.enabled:
        _status_label["foreground"] = "yellow"
    else:
        _status_label["foreground"] = "green"
    if _toggle_btn is not None:
        _toggle_btn["text"] = "Resume" if not cfg.enabled else "Pause"


def _maybe_autostart_local() -> None:
    global _local_proc
    if not config.get_bool(K_AUTOSTART, default=False):
        return
    cmd_str = (config.get_str(K_AUTOSTART_CMD) or "").strip()
    if not cmd_str or _sender is None:
        return
    ok, _ = _sender.ping()
    if ok:
        return
    try:
        args = shlex.split(cmd_str, posix=(os.name != "nt"))
        kwargs: dict[str, Any] = {
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
        }
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        _local_proc = subprocess.Popen(args, **kwargs)
        logger.info("Auto-started local ED-Bridge (pid=%s)", _local_proc.pid)
    except Exception:
        logger.exception("Failed to auto-start local ED-Bridge")


def plugin_start3(plugin_dir: str) -> str:
    """Initialize ED-Bridge spool, sender thread, and optional local daemon."""
    global _spool, _sender, _edmc_version_str
    ver_tuple, _edmc_version_str = _get_edmc_version()
    if ver_tuple < MIN_EDMC_VERSION:
        msg = f"EDBridge requires EDMC 5.8.0+ (found {_edmc_version_str})"
        logger.warning(msg)
        plug.show_error(msg)
        return "EDBridge"

    db_path = os.path.join(plugin_dir, "edbridge_spool.db")
    _spool = EventSpool(db_path)
    _sender = EventSender(
        _spool,
        _read_sender_config(),
        timeout_session.new_session,
        logger=logger,
        on_status=_signal_ui_update,
        on_auth_error=_on_auth_error,
    )
    _sender.start()
    _maybe_autostart_local()
    logger.info("EDBridge v%s started (EDMC %s)", VERSION, _edmc_version_str)
    return "EDBridge"


def plugin_stop() -> None:
    """Flush and stop worker thread without making tkinter calls."""
    global _sender, _spool, _local_proc
    if _sender is not None:
        _sender.stop(timeout=3.0)
        _sender = None
    if _spool is not None:
        _spool.close()
        _spool = None
    if _local_proc is not None and config.get_bool(K_AUTOSTART_STOP, default=True):
        try:
            _local_proc.terminate()
            _local_proc.wait(timeout=3.0)
        except Exception:
            pass
        _local_proc = None
    logger.info("EDBridge stopped")


def _toggle_enabled() -> None:
    if _sender is None:
        return
    new_val = not bool(config.get_bool(K_ENABLED, default=True))
    config.set(K_ENABLED, new_val)
    _sender.update_config(_read_sender_config())


def plugin_app(parent: tk.Frame) -> tuple[tk.Label, tk.Frame]:
    """Render compact status row with a quick Pause/Resume button."""
    global _parent_widget, _status_label, _toggle_btn
    _parent_widget = parent
    label = tk.Label(parent, text="EDBridge:")
    frame = tk.Frame(parent)
    _status_label = tk.Label(frame, text="Starting...")
    _status_label.pack(side=tk.LEFT)
    _toggle_btn = tk.Button(frame, text="Pause", command=_toggle_enabled)
    _toggle_btn.pack(side=tk.LEFT, padx=(6, 0))
    parent.bind_all("<<EDBridgeStatus>>", _refresh_status_label, add="+")
    _refresh_status_label()
    return label, frame


def plugin_prefs(parent: nb.Notebook, cmdr: str, is_beta: bool) -> tk.Frame:
    """Build the ED-Bridge settings tab using myNotebook widgets."""
    frame = nb.Frame(parent)
    frame.columnconfigure(1, weight=1)

    _pref_vars.clear()
    _pref_vars[K_ENABLED] = tk.BooleanVar(value=bool(config.get_bool(K_ENABLED, default=True)))
    _pref_vars[K_URL] = tk.StringVar(value=config.get_str(K_URL) or "http://127.0.0.1:8765")
    _pref_vars[K_TOKEN] = tk.StringVar(value=config.get_str(K_TOKEN) or "")
    _pref_vars[K_AUTO_POST] = tk.BooleanVar(
        value=bool(config.get_bool(K_AUTO_POST, default=True))
    )
    _pref_vars[K_AUTO_RECORD] = tk.BooleanVar(
        value=bool(config.get_bool(K_AUTO_RECORD, default=False))
    )
    _pref_vars[K_DASHBOARD] = tk.BooleanVar(
        value=bool(config.get_bool(K_DASHBOARD, default=False))
    )
    _pref_vars[K_CAPI_FC] = tk.BooleanVar(value=bool(config.get_bool(K_CAPI_FC, default=False)))
    _pref_vars[K_EVENTS] = tk.StringVar(value=", ".join(sorted(_get_allowlist())))
    _pref_vars[K_AUTOSTART] = tk.BooleanVar(
        value=bool(config.get_bool(K_AUTOSTART, default=False))
    )
    _pref_vars[K_AUTOSTART_CMD] = tk.StringVar(value=config.get_str(K_AUTOSTART_CMD) or "")
    _pref_vars[K_AUTOSTART_STOP] = tk.BooleanVar(
        value=bool(config.get_bool(K_AUTOSTART_STOP, default=True))
    )

    row = 0
    nb.Checkbutton(frame, text="Enable ED-Bridge", variable=_pref_vars[K_ENABLED]).grid(
        row=row, column=0, columnspan=2, sticky=tk.W, padx=10, pady=4
    )
    row += 1
    nb.Label(frame, text="ED-Bridge URL:").grid(row=row, column=0, sticky=tk.W, padx=10, pady=2)
    nb.EntryMenu(frame, textvariable=_pref_vars[K_URL]).grid(
        row=row, column=1, sticky=tk.EW, padx=10, pady=2
    )
    row += 1
    nb.Label(frame, text="Ingest Token:").grid(row=row, column=0, sticky=tk.W, padx=10, pady=2)
    nb.EntryMenu(frame, textvariable=_pref_vars[K_TOKEN], show="*").grid(
        row=row, column=1, sticky=tk.EW, padx=10, pady=2
    )
    row += 1
    nb.Checkbutton(
        frame, text="Auto-post updates (Discord / destinations)", variable=_pref_vars[K_AUTO_POST]
    ).grid(row=row, column=0, columnspan=2, sticky=tk.W, padx=10, pady=2)
    row += 1
    nb.Checkbutton(
        frame,
        text="Auto-record to Raven Colonial (LEAVE OFF if using SrvSurvey / EDMC-Ravencolonial!)",
        variable=_pref_vars[K_AUTO_RECORD],
    ).grid(row=row, column=0, columnspan=2, sticky=tk.W, padx=10, pady=2)
    row += 1
    nb.Checkbutton(
        frame,
        text="Forward Fleet Carrier CAPI snapshots (Live galaxy only)",
        variable=_pref_vars[K_CAPI_FC],
    ).grid(row=row, column=0, columnspan=2, sticky=tk.W, padx=10, pady=2)
    row += 1
    nb.Checkbutton(
        frame,
        text="Forward Status.json flag changes (dashboard_entry)",
        variable=_pref_vars[K_DASHBOARD],
    ).grid(row=row, column=0, columnspan=2, sticky=tk.W, padx=10, pady=2)
    row += 1
    nb.Label(frame, text="Events (comma-separated):").grid(
        row=row, column=0, sticky=tk.W, padx=10, pady=2
    )
    nb.EntryMenu(frame, textvariable=_pref_vars[K_EVENTS]).grid(
        row=row, column=1, sticky=tk.EW, padx=10, pady=2
    )
    row += 1
    nb.Checkbutton(
        frame,
        text="Auto-start local ED-Bridge when EDMC opens",
        variable=_pref_vars[K_AUTOSTART],
    ).grid(row=row, column=0, columnspan=2, sticky=tk.W, padx=10, pady=4)
    row += 1
    nb.Label(frame, text="Auto-start command:").grid(
        row=row, column=0, sticky=tk.W, padx=10, pady=2
    )
    nb.EntryMenu(frame, textvariable=_pref_vars[K_AUTOSTART_CMD]).grid(
        row=row, column=1, sticky=tk.EW, padx=10, pady=2
    )
    row += 1
    nb.Checkbutton(
        frame,
        text="Stop local ED-Bridge when EDMC closes",
        variable=_pref_vars[K_AUTOSTART_STOP],
    ).grid(row=row, column=0, columnspan=2, sticky=tk.W, padx=10, pady=2)
    row += 1

    test_lbl = nb.Label(frame, text="")
    test_lbl.grid(row=row, column=1, sticky=tk.W, padx=10, pady=6)

    def _run_test() -> None:
        if _sender is None:
            test_lbl["text"] = "Sender not running"
            return
        tmp_cfg = _read_sender_config()
        tmp_cfg.url = str(_pref_vars[K_URL].get()).strip()
        tmp_cfg.token = str(_pref_vars[K_TOKEN].get()).strip()
        _sender.update_config(tmp_cfg)
        ok, msg = _sender.ping()
        test_lbl["text"] = msg
        test_lbl["foreground"] = "green" if ok else "red"

    nb.Button(frame, text="Test Connection", command=_run_test).grid(
        row=row, column=0, sticky=tk.W, padx=10, pady=6
    )
    return frame


def prefs_changed(cmdr: str, is_beta: bool) -> None:
    """Persist settings and reload the sender configuration."""
    if not _pref_vars:
        return
    for key in (
        K_ENABLED,
        K_AUTO_POST,
        K_AUTO_RECORD,
        K_DASHBOARD,
        K_CAPI_FC,
        K_AUTOSTART,
        K_AUTOSTART_STOP,
    ):
        config.set(key, bool(_pref_vars[key].get()))
    for key in (K_URL, K_TOKEN, K_AUTOSTART_CMD):
        config.set(key, str(_pref_vars[key].get()).strip())
    ev_list = [e.strip() for e in str(_pref_vars[K_EVENTS].get()).split(",") if e.strip()]
    config.set(K_EVENTS, ev_list)
    if _sender is not None:
        _sender.update_config(_read_sender_config())


def _slice_state(state: dict[str, Any]) -> dict[str, Any]:
    keys = (
        "FID",
        "ShipType",
        "ShipName",
        "CargoCapacity",
        "SystemAddress",
        "SystemName",
        "StarPos",
        "StationName",
        "MarketID",
        "StationType",
        "IsDocked",
    )
    return {k: state[k] for k in keys if k in state and state[k] is not None}


def journal_entry(
    cmdr: str,
    is_beta: bool,
    system: str | None,
    station: str | None,
    entry: dict[str, Any],
    state: dict[str, Any],
) -> str | None:
    """Enqueue allowlisted live journal events for the background sender."""
    if _sender is None or is_beta or not monitor.is_live_galaxy():
        return None
    ev_name = str(entry.get("event", ""))
    if not ev_name:
        return None
    if ev_name not in _get_allowlist() and ev_name not in ("StartUp", "Shutdown", "ShutDown"):
        return None

    cfg = _sender.get_config()
    fid = str(state.get("FID", ""))
    _sender.enqueue(
        {
            "cmdr": cmdr or "",
            "fid": fid,
            "auto_record": cfg.auto_record,
            "auto_post": cfg.auto_post,
            "event": {
                "event_id": make_event_id(fid, entry),
                "kind": "journal",
                "system": system,
                "station": station,
                "entry": entry,
                "state": _slice_state(state),
            },
        }
    )
    return None


def journal_entry_cqc(
    cmdr: str, is_beta: bool, entry: dict[str, Any], state: dict[str, Any]
) -> str | None:
    """Ignore Arena (CQC) sessions."""
    return None


def dashboard_entry(cmdr: str, is_beta: bool, entry: dict[str, Any]) -> None:
    """Optionally forward Status.json flag changes when enabled."""
    global _last_flags
    if _sender is None or is_beta or not config.get_bool(K_DASHBOARD, default=False):
        return
    flags = entry.get("Flags")
    if flags is None or flags == _last_flags:
        return
    _last_flags = int(flags)
    cfg = _sender.get_config()
    _sender.enqueue(
        {
            "cmdr": cmdr or "",
            "fid": "",
            "auto_record": False,
            "auto_post": cfg.auto_post,
            "event": {
                "event_id": make_event_id(
                    cmdr or "", {"dashboard_flags": _last_flags, "ts": entry.get("timestamp")}
                ),
                "kind": "dashboard",
                "entry": entry,
            },
        }
    )


def capi_fleetcarrier(data: CAPIData) -> None:
    """Optionally forward Live galaxy Fleet Carrier CAPI snapshots."""
    if _sender is None or not config.get_bool(K_CAPI_FC, default=False):
        return
    if getattr(data, "source_host", None) != SERVER_LIVE:
        return
    cfg = _sender.get_config()
    payload = dict(data)
    cmdr = str(getattr(data, "request_cmdr", "") or "")
    _sender.enqueue(
        {
            "cmdr": cmdr,
            "fid": "",
            "auto_record": cfg.auto_record,
            "auto_post": cfg.auto_post,
            "event": {
                "event_id": make_event_id(
                    cmdr, {"capi_fc": payload.get("name", {}), "ts": payload.get("timestamp")}
                ),
                "kind": "capi_fleetcarrier",
                "entry": payload,
            },
        }
    )
