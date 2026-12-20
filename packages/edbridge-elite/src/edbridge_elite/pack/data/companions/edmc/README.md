# EDBridge EDMC Companion Plugin

Streams realtime Elite Dangerous journal events (and optional Fleet Carrier CAPI / Status.json flag changes) from **EDMarketConnector 5.8.0+** to your **ED-Bridge** server so progress recording and Discord postings happen automatically while you play.

## Requirements
* **EDMarketConnector 5.8.0 or newer** (provides `SystemAddress` and `MarketID` in `state`).
* A running **ED-Bridge** server (either on your PC or a shared squadron server) and your ingest token.

## Installation
1. Copy the `EDBridge` folder into your EDMC `plugins` directory:
   * **Windows:** `%LOCALAPPDATA%\EDMarketConnector\plugins\EDBridge`
   * **Linux:** `~/.local/share/EDMarketConnector/plugins/EDBridge`
   * **macOS:** `~/Library/Application Support/EDMarketConnector/plugins/EDBridge`
2. Restart EDMC.
3. Open **File → Settings → EDBridge**, enter your **ED-Bridge URL** and **Ingest Token**, and click **Test Connection**.

## Automation Options
* **Auto-post updates (on by default):** Lets ED-Bridge post your deliveries/events to configured destinations (e.g., Discord).
* **Auto-record to Raven Colonial (off by default):** Lets ED-Bridge write your contributions back to Raven Colonial.
  > **Warning:** Leave this **OFF** if you already use **SrvSurvey** or **EDMC-Ravencolonial**, or your deliveries may be recorded twice.
* **Auto-start local ED-Bridge (optional):** For solo PCs, provide the command (e.g. `F:\EDBridge\.venv\Scripts\edbridge.exe run --config F:\EDBridge\config.yaml`) so EDMC automatically launches ED-Bridge silently in the background when you open EDMC.

## Debugging
Launch EDMC with `--debug-sender edbridge` to capture outgoing JSON payloads to `%TEMP%\EDMarketConnector\http_debug\edbridge.log` without hitting a live server.

To temporarily disable the plugin without deleting it, rename the folder to `EDBridge.disabled`.
