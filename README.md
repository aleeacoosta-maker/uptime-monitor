# Uptime Monitor for PhoneBox

**English** · [Español](README.es.md)

[![CI](https://github.com/aleeacoosta-maker/uptime-monitor/actions/workflows/ci.yml/badge.svg)](https://github.com/aleeacoosta-maker/uptime-monitor/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/aleeacoosta-maker/uptime-monitor)](https://github.com/aleeacoosta-maker/uptime-monitor/releases/latest)
[![License: MIT](https://img.shields.io/badge/license-MIT-30a46c)](LICENSE)
![Python](https://img.shields.io/badge/python-3.12%20%7C%203.13%20%7C%203.14-3776AB?logo=python&logoColor=white)

See at a glance, on the old phone on your desk, whether your websites, APIs and home servers are
fine: what is down, since when and why.

![The widget in Spanish, English (light), German and French, with sample data](docs/assets/phonebox-widget.png)

This repository holds two parts that work together:

- **The plugin**: a widget for [PhoneBox](https://github.com/ersinkoc/phonebox), the app that turns
  an old phone into a desk panel. Its code is in
  [`integrations/phonebox/uptime-monitor`](integrations/phonebox/uptime-monitor).
- **The monitor**: a small Python service that does the checks. PhoneBox plugins have no network
  access, so the monitor watches your services and sends a summary to PhoneBox.

> This is a community project, not affiliated with PhoneBox.

## What the widget shows

- **Services**: which ones are down, for how long and why, with 24 h uptime and latency.
- **Machines** running [Glances](https://github.com/nicolargo/glances) (a NAS, a home server, a
  Raspberry Pi): CPU, RAM, the fullest disk and temperature, in amber when over a limit.
- **Problems first**, at any size from 2×1 to a full page, in the panel's dark or white theme.
- **Six languages**: English, Spanish, German, French, Italian and Portuguese.
- **No false "all good"**: if the monitor stops, the widget turns grey and says so.

It reads only the values whose key starts with `uptime-monitor`, and has no network access.

## Install

You need PhoneBox with plugin support (tested with 0.11.7; plugins need Android 10 or later) and,
on the computer where PhoneBox runs, Python 3.12+ and [uv](https://docs.astral.sh/uv/).

**1. Start the monitor**

```bash
git clone https://github.com/aleeacoosta-maker/uptime-monitor.git
cd uptime-monitor
uv sync
cp config.example.yaml config.yaml    # what to watch: edit it
cp .env.example .env                  # settings
```

Add this line to `.env`, then run the monitor:

```dotenv
PHONEBOX_URL=http://127.0.0.1:8765
```

```bash
uv run uptime-monitor run             # dashboard on http://127.0.0.1:8080
```

On Windows, use `Copy-Item` instead of `cp`, or double-click `scripts/windows/iniciar.cmd`.

**2. Install the plugin**

1. Download `phonebox-uptime-monitor-<version>.zip` from the
   [latest release](https://github.com/aleeacoosta-maker/uptime-monitor/releases/latest).
2. In PhoneBox, open **Settings → General → Plugins**, install the .zip, check what it reads and
   switch it on.
3. In **Pages**, add the **Uptime Monitor** widget. 4×3 is a good size to start with.

The [plugin's README](integrations/phonebox/uptime-monitor/README.md) covers its options, the data
format and how to add a language.

## Watch something

```yaml
# config.yaml
services:
  - name: website
    url: https://example.com
  - name: api
    url: https://api.example.com/health
    expected_status: [200, 204]
    failure_threshold: 2          # failed checks in a row before it counts as down

hosts:                            # machines running Glances (glances -w)
  - name: nas
    url: http://192.168.1.50:61208
```

`uv run uptime-monitor validate-config` checks the file. Services can also be added and removed
from the dashboard.

## The monitor

- Asynchronous HTTP(S) checks with retries, expected status codes, keywords and TLS expiry.
- Alerts by Discord, Telegram or email: one when something goes down, one when it is back.
- Web dashboard, JSON API, Prometheus metrics and a Docker image. History in SQLite.
- Safe by default: listens on `127.0.0.1` only, secrets live in `.env`, every request has a timeout.

![The dashboard of the monitor, with sample data](docs/assets/dashboard.png)

The dashboard, the command line and the alerts are in Spanish for now; the widget is not affected.
The full reference (every setting, alerts, API, metrics, design notes) is in
[README.es.md](README.es.md).

**Docker:** `docker compose up -d --build` runs the monitor in a container. PhoneBox accepts values
only from its own computer, so for the widget run the monitor with uv, as above.

## Troubleshooting

| The widget says | What to check |
|---|---|
| *No data* | The monitor is running, `PHONEBOX_URL` is in `.env`, and the widget's push key matches `PHONEBOX_KEY`. |
| *Not updated for…* | The monitor stopped, or PhoneBox lost its connection to the phone. |
| *Off, or Glances is not running* | Open `http://<machine>:61208` in a browser on the monitor's computer. |
| *Nothing watched yet* | Add services to `config.yaml` or with the **+** button of the dashboard. |

## Contributing

Bug reports, translations and pull requests are welcome: see [CONTRIBUTING.md](CONTRIBUTING.md).
Changes are listed in [CHANGELOG.md](CHANGELOG.md), and security reports go through
[SECURITY.md](SECURITY.md).

## License

[MIT](LICENSE)
