# Changelog

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow
[Semantic Versioning](https://semver.org/). The monitor and the PhoneBox plugin share the version.

## [Unreleased]

### Fixed

- On Windows, `validate-config`, `status` and `check-once` no longer crash when their output is
  redirected to a file or a pipe.

## [0.3.0] - 2026-12-23

First public release.

### Plugin

- Live status of services and machines, problems first, at any size from 2×1 to a full page.
- English, Spanish, German, French, Italian and Portuguese, with right-to-left support.
- The cause of an outage is shown in the panel's language, whatever the monitor's language is.
- Amber warnings when a machine exceeds a CPU, RAM, disk or temperature limit.
- Options for the push key, what to show, whether to list what works, and colours.

### Monitor

- HTTP(S) checks, Glances machines, alerts by Discord, Telegram and email, dashboard, JSON API and
  Prometheus metrics.
- Pushes its status to PhoneBox (payload `schema: 2`, with `issues` and `cause` as data).
- `scripts/build_phonebox_plugin.py` checks the plugin and builds a reproducible .zip.
