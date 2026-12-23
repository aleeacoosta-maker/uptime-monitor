# Uptime Monitor for PhoneBox

A PhoneBox widget that shows, live, what [uptime-monitor](https://github.com/aleeacoosta-maker/uptime-monitor) watches:

- **Services** (websites, APIs): which ones are down, since when and why, 24 h uptime and latency.
- **Machines** running Glances (a NAS, a home server, a Raspberry Pi): CPU, RAM, the fullest disk,
  temperature, and a warning while a limit is exceeded.

Problems come first. The widget fits any size from 2×1 (just the summary) to a full page, follows
the panel's dark or white theme, and speaks English, Spanish, German, French, Italian and
Portuguese (other panel languages fall back to English).

## What you need

- **PhoneBox** with plugin support (tested with 0.11.7). PhoneBox runs plugins on its Android app
  for Android 10 and later.
- **uptime-monitor** running and pushing to PhoneBox. On the computer where the PhoneBox agent
  runs, put this in uptime-monitor's `.env` and restart it:

  ```env
  PHONEBOX_URL=http://127.0.0.1:8765
  ```

  The monitor then sends its status every 15 seconds (`PHONEBOX_INTERVAL_SECONDS`).

## Install

1. Download `phonebox-uptime-monitor-<version>.zip` from the
   [releases](https://github.com/aleeacoosta-maker/uptime-monitor/releases), or build it with `python scripts/build_phonebox_plugin.py`.
2. In PhoneBox, open **Settings › Plugins**, install the .zip and check what it asks for: it reads
   only the pushed values whose key starts with `uptime-monitor`. Switch it on.
3. Edit a page and add the **Uptime Monitor** widget. A 4×3 widget shows a handful of rows; give it
   more room to see more.

## Options

| Option | Default | What it does |
|---|---|---|
| Push key | `uptime-monitor` | Must match `PHONEBOX_KEY` of the monitor. With several monitors, give each a key such as `uptime-monitor.office` and one widget per key. |
| Show | Services and machines | Or only services, or only machines: two widgets can split them. |
| Also list what works | on | Off: only problems are listed, and the widget says "All good" otherwise. |
| Colours | Like the panel | Or force colours for a dark or a light panel. |

## What it shows

- **Header**: the overall state ("All systems operational", "Operational, 1 warning", "2 down"),
  what is down, and how many of all are fine.
- **Rows**: machines that do not answer and services that are down first, then machines with a
  warning, then the rest. A down row counts the time since it went down.
- **Footer**: how old the data is. With no update for three intervals (at least a minute) the
  widget turns grey and says so; if the monitor stops, PhoneBox drops the value after its `ttl`.
- Rows that do not fit are left out from the end, and counted as "+3 more".

## Privacy

The widget runs in PhoneBox's sandbox: no network, no storage, no access to the agent or to other
widgets. It reads only the values uptime-monitor pushes to your own PhoneBox agent, and everything
stays between your computer and your phone. The widget writes every text with `textContent`, so
nothing pushed is ever run as code.

## The data it reads

uptime-monitor pushes one JSON document per key (`POST /api/push/<key>` of the agent). Its fields,
format version 2 (`schema`):

- `total`, `up`, `down`: counts of services and machines; `interval_seconds` and `ttl`.
- `services[]`: `name`, `status` (`up`, `down` or `unknown`), `uptime_24h`, `latency_ms`,
  `down_since`, `reason` and `cause`.
- `hosts[]`: `name`, `status`, `cpu`, `memory`, `disk` (the fullest one) and `disk_mount`,
  `temperature`, `down_since`, `reason`, `cause`, and `issues[]` (`kind`: `cpu`, `memory`, `temperature`
  or `disk`, with `value`, `limit`, `mount` and `since`).
- `cause`: why it is down, as data the widget can translate: `kind` (`http`, `status`, `timeout`,
  `keyword`, `redirects`, `offline`, `auth`, `certificate`, `dns` or `connection`) and its values.
  It is `null` for other errors, and the widget then shows `reason` as it is.
- `value` and `sub`: a short summary, for PhoneBox's built-in widget for pushed values.

## Translations

Each language is one file in `locales/`. To add one, copy `locales/en.json` to
`locales/<code>.json` (a PhoneBox language code), translate the texts, keep the `{placeholders}`,
and add the code to `locales` in `plugin.json`. `python scripts/build_phonebox_plugin.py --check`
tells you if anything is missing.

## License

MIT, see `LICENSE`.
