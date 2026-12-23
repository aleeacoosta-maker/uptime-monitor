"""Check the PhoneBox plugin and pack it as a .zip ready to share.

usage: python scripts/build_phonebox_plugin.py [--check] [--out DIR]

PhoneBox (https://github.com/ersinkoc/phonebox) has no plugin store: a plugin is shared as a .zip
that people install from Settings > Plugins. This script checks the plugin in
``integrations/phonebox/uptime-monitor`` against PhoneBox's rules for plugin API 1, as far as they
can be checked offline, and writes ``dist/phonebox-uptime-monitor-<version>.zip``:

* the manifest: known fields only, required fields, formats and limits;
* the files: allowed types, sizes and count, and the markup PhoneBox refuses;
* the locales: valid codes, English present, the same texts in every language;
* the JavaScript: ES5 only (the panel runs on Chromium 80 WebViews), no eval, no network, and
  values written with textContent, never innerHTML;
* privacy: no private IP address, e-mail address or user folder in any file.

PhoneBox checks the plugin again when it installs it. The .zip is reproducible: the same files
always give the same bytes. Only the standard library is used, so it runs anywhere.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import zipfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = ROOT / "integrations" / "phonebox" / "uptime-monitor"
DIST_DIR = ROOT / "dist"

KIB = 1024
MANIFEST_FIELDS = {
    "api", "id", "name", "description", "version", "author", "license", "homepage",
    "minPhoneBox", "icon", "reads", "locales", "widgets",
}  # fmt: skip
REQUIRED_FIELDS = {"api", "id", "name", "description", "version", "author", "license", "widgets"}
WIDGET_FIELDS = {"id", "name", "desc", "html", "css", "js", "w", "h", "minW", "minH", "options"}
OPTION_TYPES = {"text", "textarea", "number", "bool", "select", "multi", "color", "lines"}
OPTION_LAYOUT = {"section"}
STATE_FIELDS = {"pc", "audio", "ping", "media"}
LANGUAGES = {
    "en", "tr", "de", "fr", "es", "it", "pt", "pt-BR", "ro", "nl", "pl", "ru", "el", "vi", "zh",
    "ja", "ko", "id", "th", "uk", "hi", "cs", "ar", "fa", "zh-Hant",
}  # fmt: skip
SUFFIXES = {".json", ".html", ".css", ".js", ".png", ".webp", ".jpg", ".svg", ".woff2", ".md"}
TEXT_SUFFIXES = {".json", ".html", ".css", ".js", ".svg", ".md"}
ICON_SUFFIXES = {".png", ".webp", ".svg"}
MAX_FILES, MAX_FILE, MAX_TOTAL = 100, 512 * KIB, 2 * 1024 * KIB
MAX_MANIFEST, MAX_ICON, MAX_LOCALE = 32 * KIB, 64 * KIB, 16 * KIB

ID = re.compile(r"[a-z0-9][a-z0-9-]{1,39}")
WIDGET_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,23}")
SEMVER = re.compile(r"\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?")
LOCALE_KEY = re.compile(
    r"name|description|ui\.[A-Za-z0-9_.-]+|widgets\.(?P<widget>[a-z0-9-]+)\."
    r"(?:name|desc|options\.(?P<option>[A-Za-z0-9_-]+)\.(?:label|section|choices\.(?P<choice>.+)))"
)
REFUSED_MARKUP = re.compile(
    r"<base\b|<meta\s+http-equiv|<link\b|<iframe\b|<object\b|<embed\b|<form\b|@import", re.I
)
# JavaScript the panel's old WebViews cannot run, or that a plugin must not do.
NOT_ES5 = {
    "arrow function": re.compile(r"=>"),
    "template literal": re.compile(r"`"),
    "let/const": re.compile(r"\b(?:let|const)\s"),
    "class": re.compile(r"\bclass\s+[A-Za-z_$]"),
    "optional chaining or ??": re.compile(r"\?\.|\?\?"),
    "spread": re.compile(r"\.\.\.[A-Za-z_$\[]"),
}
FORBIDDEN_JS = {
    "eval": re.compile(r"\beval\s*\(|\bnew\s+Function\s*\("),
    "network": re.compile(r"\bfetch\s*\(|XMLHttpRequest|WebSocket|EventSource|sendBeacon"),
    "innerHTML": re.compile(r"\.(?:inner|outer)HTML\b|insertAdjacentHTML|document\.write"),
}
PERSONAL = {
    "private IP address": re.compile(
        r"\b(?:10\.\d{1,3}|172\.(?:1[6-9]|2\d|3[01])|192\.168)\.\d{1,3}\.\d{1,3}\b"
    ),
    "e-mail address": re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b"),
    "user folder": re.compile(r"[A-Za-z]:[\\/]+Users[\\/]|/home/[a-z]|/Users/[A-Za-z]"),
}
_STRINGS_AND_COMMENTS = re.compile(
    r"//[^\n]*|/\*.*?\*/|\"(?:\\.|[^\"\\\n])*\"|'(?:\\.|[^'\\\n])*'|/(?:\\.|[^/\\\n])+/[gimsuy]*",
    re.S,
)


class PluginError(Exception):
    """The plugin breaks one or more rules; ``problems`` lists them all."""

    def __init__(self, problems: list[str]) -> None:
        super().__init__("\n".join(problems))
        self.problems = problems


def plugin_files(folder: Path) -> list[Path]:
    """Every file of the plugin, in a stable order."""
    return sorted((p for p in folder.rglob("*") if p.is_file()), key=lambda p: p.as_posix())


def load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def check_plugin(folder: Path = PLUGIN_DIR) -> dict[str, Any]:
    """The manifest of the plugin in ``folder``; :class:`PluginError` if it breaks a rule."""
    problems: list[str] = []
    manifest_path = folder / "plugin.json"
    try:
        manifest = load_json(manifest_path)
    except (OSError, ValueError) as exc:
        raise PluginError([f"plugin.json: cannot be read ({exc})"]) from exc
    if not isinstance(manifest, dict):
        raise PluginError(["plugin.json: must be a JSON object"])

    _check_manifest(manifest, folder, problems)
    files = plugin_files(folder)
    _check_files(files, folder, problems)
    _check_locales(manifest, folder, problems)
    for path in files:
        _check_content(path, folder, problems)
    if problems:
        raise PluginError(problems)
    return manifest


def _check_manifest(manifest: dict[str, Any], folder: Path, problems: list[str]) -> None:
    def problem(text: str) -> None:
        problems.append(f"plugin.json: {text}")

    for field in sorted(set(manifest) - MANIFEST_FIELDS):
        problem(f"unknown field {field!r}")
    for field in sorted(REQUIRED_FIELDS - set(manifest)):
        problem(f"missing field {field!r}")
    if manifest.get("api") != 1:
        problem("api must be 1")
    plugin_id = manifest.get("id")
    if not isinstance(plugin_id, str) or not ID.fullmatch(plugin_id):
        problem("id must match [a-z0-9][a-z0-9-]{1,39}")
    elif plugin_id != folder.name:
        problem(f"id {plugin_id!r} must equal the folder name {folder.name!r}")
    for field, limit in (("name", 40), ("description", 200)):
        value = manifest.get(field)
        if not isinstance(value, str) or not value.strip() or len(value) > limit:
            problem(f"{field} must be text of 1 to {limit} characters")
    for field in ("version", "minPhoneBox"):
        value = manifest.get(field)
        if (field == "version" or value is not None) and not (
            isinstance(value, str) and SEMVER.fullmatch(value)
        ):
            problem(f"{field} must be a SemVer version such as 1.2.3")
    for field in ("author", "license"):
        if not isinstance(manifest.get(field), str) or not manifest[field].strip():
            problem(f"{field} must be text")
    homepage = manifest.get("homepage")
    if homepage is not None and not (isinstance(homepage, str) and homepage.startswith("https://")):
        problem("homepage must be an https:// address")
    icon = manifest.get("icon")
    if icon is not None:
        icon_path = folder / str(icon)
        if Path(str(icon)).suffix not in ICON_SUFFIXES or not icon_path.is_file():
            problem("icon must be an existing .png, .webp or .svg file")
        elif icon_path.stat().st_size > MAX_ICON:
            problem("icon must be 64 KB at most")
    _check_reads(manifest.get("reads"), problem)
    widgets = manifest.get("widgets")
    if not isinstance(widgets, list) or not 1 <= len(widgets) <= 8:
        problem("widgets must list 1 to 8 widgets")
        return
    seen: set[str] = set()
    for widget in widgets:
        _check_widget(widget, folder, seen, problem)


def _check_reads(reads: Any, problem: Any) -> None:
    if reads is None:
        return
    if not isinstance(reads, dict) or set(reads) - {"push", "state"}:
        problem("reads may only have 'push' and 'state'")
        return
    push = reads.get("push", [])
    if not isinstance(push, list) or len(push) > 32:
        problem("reads.push must be a list of 32 keys at most")
    else:
        for key in push:
            plain = key[:-1] if isinstance(key, str) and key.endswith("*") else key
            if not isinstance(plain, str) or "*" in plain or len(key) > 65:
                problem(f"reads.push: invalid key {key!r}")
            elif key.endswith("*") and len(plain) < 3:
                problem(f"reads.push: {key!r} needs 3 characters before the '*'")
    state = reads.get("state", [])
    if not isinstance(state, list) or set(state) - STATE_FIELDS:
        problem(f"reads.state may only list {sorted(STATE_FIELDS)}")


def _check_widget(widget: Any, folder: Path, seen: set[str], problem: Any) -> None:
    if not isinstance(widget, dict):
        problem("each widget must be an object")
        return
    wid = widget.get("id")
    if not isinstance(wid, str) or not WIDGET_ID.fullmatch(wid) or wid in seen:
        problem(f"widget id {wid!r} must match [a-z0-9][a-z0-9-]{{0,23}} and be unique")
        wid = str(wid)
    seen.add(wid)
    where = f"widget {wid!r}"
    for field in sorted(set(widget) - WIDGET_FIELDS):
        problem(f"{where}: unknown field {field!r}")
    for field in ("name", "desc"):
        if not isinstance(widget.get(field), str) or not widget[field].strip():
            problem(f"{where}: {field} must be text")
    html = widget.get("html")
    if not isinstance(html, str) or not html.endswith(".html") or not (folder / html).is_file():
        problem(f"{where}: html must be an existing .html file")
    for field, suffix in (("css", ".css"), ("js", ".js")):
        names = widget.get(field, [])
        if not isinstance(names, list) or any(
            not isinstance(n, str) or not n.endswith(suffix) or not (folder / n).is_file()
            for n in names
        ):
            problem(f"{where}: {field} must list existing {suffix} files")
    sizes: dict[str, int] = {}
    for name in ("w", "h", "minW", "minH"):
        value = widget.get(name)
        if isinstance(value, int) and not isinstance(value, bool):
            sizes[name] = value
    if len(sizes) < 4:
        problem(f"{where}: w, h, minW and minH must be whole numbers")
    elif not (1 <= sizes["minW"] <= sizes["w"] <= 12 and 1 <= sizes["minH"] <= sizes["h"] <= 18):
        problem(f"{where}: sizes must fit 1 <= minW <= w <= 12 and 1 <= minH <= h <= 18")
    options = widget.get("options", [])
    if not isinstance(options, list) or len(options) > 32:
        problem(f"{where}: options must list 32 options at most")
        return
    keys: set[str] = set()
    for option in options:
        _check_option(option, keys, f"{where}, option", problem)


def _check_option(option: Any, keys: set[str], where: str, problem: Any) -> None:
    if not isinstance(option, dict):
        problem(f"{where}: must be an object")
        return
    key, kind = option.get("key"), option.get("type")
    if kind in OPTION_LAYOUT:
        return
    if not isinstance(key, str) or not key or key in keys:
        problem(f"{where} {key!r}: needs a unique key")
    keys.add(str(key))
    if kind not in OPTION_TYPES:
        problem(f"{where} {key!r}: type {kind!r} is not allowed in a plugin")
    if not isinstance(option.get("label"), str) or not option["label"].strip():
        problem(f"{where} {key!r}: needs a label")
    if kind in {"select", "multi"}:
        values = choice_values(option)
        if not values:
            problem(f"{where} {key!r}: needs choices")
        default = option.get("default")
        defaults = default if kind == "multi" and isinstance(default, list) else [default]
        if any(value not in values for value in defaults):
            problem(f"{where} {key!r}: the default must be one of the choices")
    elif kind == "bool" and not isinstance(option.get("default"), bool):
        problem(f"{where} {key!r}: a bool option needs a true/false default")


def choice_values(option: dict[str, Any]) -> list[str]:
    """The values of a select option: ``[value, label]`` pairs or plain values."""
    values = []
    for choice in option.get("choices") or []:
        value = choice[0] if isinstance(choice, list) and choice else choice
        if isinstance(value, str):
            values.append(value)
    return values


def _is_doc(path: Path) -> bool:
    """LICENSE and README files, which PhoneBox keeps and never sends to the phone."""
    return path.name.upper().startswith(("LICENSE", "README"))


def _check_files(files: list[Path], folder: Path, problems: list[str]) -> None:
    if len(files) > MAX_FILES:
        problems.append(f"{len(files)} files: a plugin may have {MAX_FILES} at most")
    total = 0
    for path in files:
        name = path.relative_to(folder).as_posix()
        size = path.stat().st_size
        total += size
        if not (path.suffix in SUFFIXES or _is_doc(path)) or path.name.startswith("."):
            problems.append(f"{name}: this file type is not allowed in a plugin")
        if path.is_symlink():
            problems.append(f"{name}: links are not allowed")
        if size > MAX_FILE:
            problems.append(f"{name}: {size} bytes, a file may have {MAX_FILE} at most")
    if (folder / "plugin.json").stat().st_size > MAX_MANIFEST:
        problems.append("plugin.json: 32 KB at most")
    if total > MAX_TOTAL:
        problems.append(f"{total} bytes in all: a plugin may have {MAX_TOTAL} at most")
    names = {p.relative_to(folder).as_posix().casefold() for p in files}
    if len(names) != len(files):
        problems.append("two files have names that differ only in case")


def _check_locales(manifest: dict[str, Any], folder: Path, problems: list[str]) -> None:
    codes = manifest.get("locales")
    files = sorted((folder / "locales").glob("*.json")) if (folder / "locales").is_dir() else []
    if codes is None:
        if files:
            problems.append("locales/ has files but plugin.json lists no locales")
        return
    if not isinstance(codes, list) or not codes or len(set(codes)) != len(codes):
        problems.append("plugin.json: locales must list language codes once each")
        return
    if "en" not in codes:
        problems.append(
            "plugin.json: locales must include 'en' (PhoneBox: manifest.englishMissing)"
        )
    problems.extend(
        f"plugin.json: {code!r} is not one of PhoneBox's languages"
        for code in codes
        if code not in LANGUAGES
    )
    listed = {f"{code}.json" for code in codes}
    problems.extend(
        f"locales/{path.name}: not listed in plugin.json"
        for path in files
        if path.name not in listed
    )
    widgets = {w.get("id"): w for w in manifest.get("widgets", []) if isinstance(w, dict)}
    texts: dict[str, set[str]] = {}
    for code in codes:
        path = folder / "locales" / f"{code}.json"
        where = f"locales/{code}.json"
        if not path.is_file():
            problems.append(f"{where}: missing")
            continue
        if path.stat().st_size > MAX_LOCALE:
            problems.append(f"{where}: 16 KB at most")
        try:
            data = load_json(path)
        except ValueError as exc:
            problems.append(f"{where}: not valid JSON ({exc})")
            continue
        if not isinstance(data, dict) or not all(isinstance(v, str) for v in data.values()):
            problems.append(f"{where}: must be a flat object of texts")
            continue
        problems.extend(
            f"{where}: {key!r} does not name a text of this plugin"
            for key in data
            if not _known_locale_key(key, widgets)
        )
        texts[code] = set(data)
    english = texts.get("en", set())
    for code, keys in texts.items():
        if code != "en" and keys != english:
            missing, extra = sorted(english - keys), sorted(keys - english)
            problems.append(
                f"locales/{code}.json: differs from en.json (missing {missing}, extra {extra})"
            )


def _known_locale_key(key: str, widgets: dict[Any, dict[str, Any]]) -> bool:
    match = LOCALE_KEY.fullmatch(key)
    if match is None:
        return False
    if match["widget"] is None:
        return True
    widget = widgets.get(match["widget"])
    if widget is None:
        return False
    if match["option"] is None:
        return True
    option = next((o for o in widget.get("options", []) if o.get("key") == match["option"]), None)
    if option is None:
        return False
    return match["choice"] is None or match["choice"] in choice_values(option)


def _check_content(path: Path, folder: Path, problems: list[str]) -> None:
    name = path.relative_to(folder).as_posix()
    if path.suffix not in TEXT_SUFFIXES and not _is_doc(path):
        return
    text = path.read_text(encoding="utf-8")
    for what, pattern in PERSONAL.items():
        found = pattern.search(text)
        if found:
            problems.append(
                f"{name}: contains a {what} ({found.group(0)!r}): nothing personal may ship"
            )
    if path.suffix in {".html", ".css"}:
        found = REFUSED_MARKUP.search(text)
        if found:
            problems.append(f"{name}: PhoneBox refuses {found.group(0)!r} in plugin markup")
    if path.suffix == ".js":
        code = _STRINGS_AND_COMMENTS.sub(" ", text)
        for what, pattern in {**NOT_ES5, **FORBIDDEN_JS}.items():
            if pattern.search(code):
                problems.append(f"{name}: uses {what}, which a PhoneBox plugin must not")


def build(folder: Path = PLUGIN_DIR, out_dir: Path = DIST_DIR) -> Path:
    """Check the plugin and write its reproducible .zip; returns the path of the .zip."""
    manifest = check_plugin(folder)
    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / f"phonebox-{manifest['id']}-{manifest['version']}.zip"
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
        for path in plugin_files(folder):
            info = zipfile.ZipInfo(
                path.relative_to(folder).as_posix(), date_time=(2026, 1, 1, 0, 0, 0)
            )
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            archive.writestr(info, path.read_bytes(), compresslevel=9)
    return target


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true", help="only check, write nothing")
    parser.add_argument("--out", type=Path, default=DIST_DIR, help="folder for the .zip")
    args = parser.parse_args(argv)
    try:
        if args.check:
            manifest = check_plugin()
            say(f"OK: {manifest['id']} {manifest['version']} follows PhoneBox's plugin rules")
            return 0
        target = build(out_dir=args.out)
    except PluginError as exc:
        say("The plugin breaks PhoneBox's rules:", *exc.problems, error=True)
        return 1
    digest = hashlib.sha256(target.read_bytes()).hexdigest()
    say(
        str(target.relative_to(ROOT) if target.is_relative_to(ROOT) else target),
        f"{target.stat().st_size} bytes, sha256 {digest}",
    )
    return 0


def say(first: str, *details: str, error: bool = False) -> None:
    """Write a line, and each detail indented under it, to stdout (or stderr)."""
    stream = sys.stderr if error else sys.stdout
    stream.write("\n  - ".join((first, *details)) + "\n")


if __name__ == "__main__":
    sys.exit(main())
