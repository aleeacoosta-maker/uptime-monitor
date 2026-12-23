# Contributing

Thanks for helping. For anything larger than a fix or a translation, please open an issue first.

## Set up

```bash
uv sync
uv run ruff format .
uv run ruff check .
uv run mypy
uv run pytest
```

CI runs the same commands on Linux and Windows, and all of them must pass.

## Working on the plugin

The plugin is in `integrations/phonebox/uptime-monitor`. Check it against PhoneBox's rules, or build
the .zip, with:

```bash
python scripts/build_phonebox_plugin.py --check
python scripts/build_phonebox_plugin.py
```

- Write plain ES5: the panel runs on Android WebViews as old as Chromium 80.
- Write values with `textContent`, never `innerHTML`.
- Every text lives in the `EN` dictionary of `status.js` and in each file of `locales/`.

**Adding a language:** copy `locales/en.json` to `locales/<code>.json`, translate the values, keep
the `{placeholders}`, and add the code to `locales` in `plugin.json`.

## Privacy

Use example data only: `example.com`, made-up names and `192.168.1.50`. Never commit `.env`,
`config.yaml` or `data/`; they are in `.gitignore`.

## Releasing

1. Set the same version in `src/uptime_monitor/__init__.py` and `plugin.json`, and add it to
   `CHANGELOG.md`.
2. Push a tag `v<version>`. The release workflow runs the checks, builds the plugin and publishes
   the .zip with its SHA-256.
