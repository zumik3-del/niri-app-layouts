#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Switch the niri keyboard layout based on the focused window's app_id.

niri does not have a per-window layout option.  This daemon listens to niri's
official IPC event stream and calls `niri msg action switch-layout` when focus
moves to a window that matches a rule in
$XDG_CONFIG_HOME/niri/app-layouts.toml (usually ~/.config/niri/app-layouts.toml).
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import time
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

NIRI = shutil.which("niri") or "/usr/bin/niri"
CONFIG_HOME = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config"))
CONFIG_PATH = CONFIG_HOME / "niri" / "app-layouts.toml"

LOG = logging.getLogger("niri-app-layouts")


@dataclass(frozen=True)
class Rule:
    layout: str | int
    app_id: re.Pattern[str] | None = None
    title: re.Pattern[str] | None = None


@dataclass
class Config:
    apps: dict[str, str | int] = field(default_factory=dict)
    rules: list[Rule] = field(default_factory=list)
    default: str | int | None = None
    _apps_casefold: dict[str, str | int] = field(init=False, repr=False)

    def __post_init__(self) -> None:
        self._apps_casefold = {
            name.casefold(): value for name, value in self.apps.items()
        }

    def target_for(self, app_id: str, title: str) -> str | int | None:
        """Return the configured layout for a window, or None to keep it."""
        for rule in self.rules:
            if rule.app_id is not None and not rule.app_id.search(app_id):
                continue
            if rule.title is not None and not rule.title.search(title):
                continue
            return rule.layout

        value = self.apps.get(app_id)
        if value is None:
            value = self._apps_casefold.get(app_id.casefold())
        if value is not None:
            return value
        return self.default


def _is_layout_value(value: Any) -> bool:
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return value >= 0
    if isinstance(value, str):
        return bool(value.strip())
    return False


def load_config(path: Path) -> Config:
    with path.open("rb") as handle:
        data = tomllib.load(handle)

    unknown = sorted(set(data) - {"default", "apps", "rules"})
    if unknown:
        raise ValueError(f"unknown top-level key(s): {', '.join(unknown)}")

    raw_apps = data.get("apps", {})
    if raw_apps is None:
        raw_apps = {}
    if not isinstance(raw_apps, dict):
        raise ValueError("apps: expected a table")

    apps: dict[str, str | int] = {}
    casefold_names: dict[str, str] = {}
    for name, value in raw_apps.items():
        key = str(name)
        if not key.strip():
            raise ValueError("apps: empty app_id")
        if key != key.strip():
            raise ValueError(f"apps.{key!r}: leading or trailing whitespace")
        folded = key.casefold()
        if folded in casefold_names:
            raise ValueError(
                f"apps: {casefold_names[folded]!r} and {key!r} "
                "differ only by letter case"
            )
        if isinstance(value, dict):
            raise ValueError(
                f"apps.{key!r}: got a nested table; quote dotted app ids, "
                f'e.g. "{key}.name" = "Russian"'
            )
        if not _is_layout_value(value):
            raise ValueError(
                f"apps.{key!r}: expected a layout name or index, got {value!r}"
            )
        apps[key] = value
        casefold_names[folded] = key

    raw_rules = data.get("rules", [])
    if raw_rules is None:
        raw_rules = []
    if not isinstance(raw_rules, list):
        raise ValueError("rules: expected an array of tables")

    rules: list[Rule] = []
    for index, item in enumerate(raw_rules):
        if not isinstance(item, dict):
            raise ValueError(f"rules[{index}]: expected a table")
        unknown = sorted(set(item) - {"layout", "app_id", "title"})
        if unknown:
            raise ValueError(f"rules[{index}]: unknown key(s): {', '.join(unknown)}")
        layout = item.get("layout")
        if not _is_layout_value(layout):
            raise ValueError(f"rules[{index}].layout: expected a layout name or index")
        app_id = item.get("app_id")
        title = item.get("title")
        if app_id is not None and not isinstance(app_id, str):
            raise ValueError(f"rules[{index}].app_id: expected a string")
        if title is not None and not isinstance(title, str):
            raise ValueError(f"rules[{index}].title: expected a string")
        if not app_id and not title:
            raise ValueError(f"rules[{index}]: needs a non-empty app_id or title")
        rules.append(
            Rule(
                layout=layout,
                app_id=re.compile(app_id) if app_id else None,
                title=re.compile(title) if title else None,
            )
        )

    default = data.get("default")
    if isinstance(default, str) and default.strip().casefold() == "keep":
        default = None
    if default is not None and not _is_layout_value(default):
        raise ValueError('default: expected a layout name, an index, or "keep"')

    return Config(apps=apps, rules=rules, default=default)


class ConfigWatcher:
    """Reload the TOML file when its mtime changes, keeping the old one on error."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.mtime: int | None = None
        self.config = Config()
        self.reload()
        if not path.exists():
            LOG.warning("config %s not found; no rules will be applied", path)

    def reload(self) -> Config:
        try:
            mtime = self.path.stat().st_mtime_ns
        except FileNotFoundError:
            if self.mtime is not None:
                LOG.warning("config %s disappeared; keeping previous rules", self.path)
                self.mtime = None
            return self.config
        except OSError as exc:
            LOG.warning(
                "cannot read config %s: %s; keeping previous rules", self.path, exc
            )
            return self.config

        if mtime == self.mtime:
            return self.config

        try:
            config = load_config(self.path)
        except Exception:
            LOG.exception("failed to load %s; keeping previous rules", self.path)
            self.mtime = mtime
            return self.config

        self.config = config
        self.mtime = mtime
        LOG.info(
            "loaded %s: %d app rule(s), %d title rule(s), default=%r",
            self.path,
            len(config.apps),
            len(config.rules),
            config.default,
        )
        return config


def _is_socket(path: Path) -> bool:
    try:
        return stat.S_ISSOCK(path.stat().st_mode)
    except OSError:
        return False


def _mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


class Niri:
    def __init__(self) -> None:
        self.env = os.environ.copy()
        socket = self.env.get("NIRI_SOCKET")
        if not socket or not _is_socket(Path(socket)):
            runtime = Path(
                self.env.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
            )
            try:
                sockets = [
                    item for item in runtime.glob("niri.*.sock") if _is_socket(item)
                ]
            except OSError:
                sockets = []
            sockets.sort(key=_mtime, reverse=True)
            if sockets:
                self.env["NIRI_SOCKET"] = str(sockets[0])

    def run(self, *args: str, timeout: float = 5.0) -> subprocess.CompletedProcess[str]:
        try:
            return subprocess.run(
                [NIRI, *args],
                capture_output=True,
                text=True,
                timeout=timeout,
                env=self.env,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise RuntimeError(f"{NIRI} {' '.join(args)} failed: {exc}") from exc

    def json(self, *args: str) -> Any:
        result = self.run(*args)
        if result.returncode != 0:
            message = result.stderr.strip() or result.stdout.strip() or "unknown error"
            raise RuntimeError(f"{NIRI} {' '.join(args)}: {message}")
        try:
            return json.loads(result.stdout)
        except json.JSONDecodeError as exc:
            raise RuntimeError(
                f"{NIRI} {' '.join(args)} returned invalid JSON: {exc}"
            ) from exc

    def layouts(self) -> dict[str, Any]:
        data = self.json("msg", "--json", "keyboard-layouts")
        if not isinstance(data, dict):
            raise RuntimeError("keyboard-layouts returned an unexpected JSON value")
        return data

    def window_by_id(self, window_id: Any) -> dict[str, Any] | None:
        data = self.json("msg", "--json", "windows")
        if not isinstance(data, list):
            return None
        for window in data:
            if isinstance(window, dict) and window.get("id") == window_id:
                return window
        return None

    def focused_window(self) -> dict[str, Any] | None:
        result = self.run("msg", "--json", "focused-window")
        if result.returncode != 0:
            LOG.debug(
                "focused-window failed: %s",
                result.stderr.strip() or result.stdout.strip() or "unknown error",
            )
            return None
        output = result.stdout.strip()
        if not output or output == "null":
            return None
        try:
            window = json.loads(output)
        except json.JSONDecodeError:
            LOG.debug("focused-window returned invalid JSON: %s", output[:200])
            return None
        return window if isinstance(window, dict) else None

    def switch_layout(self, index: int) -> None:
        result = self.run("msg", "action", "switch-layout", str(index))
        if result.returncode != 0:
            message = result.stderr.strip() or result.stdout.strip() or "unknown error"
            raise RuntimeError(f"switch-layout {index}: {message}")

    def event_stream(self) -> subprocess.Popen[str]:
        # stderr is inherited so niri's connection errors reach the journal.
        return subprocess.Popen(
            [NIRI, "msg", "--json", "event-stream"],
            stdout=subprocess.PIPE,
            text=True,
            bufsize=1,
            env=self.env,
        )


def stop_process(process: subprocess.Popen[str] | None) -> None:
    if process is None:
        return

    if process.poll() is None:
        try:
            process.terminate()
        except OSError:
            pass
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            try:
                process.kill()
            except OSError:
                pass
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                LOG.warning("niri event stream did not exit after SIGKILL")

    if process.stdout is not None:
        try:
            process.stdout.close()
        except OSError:
            pass


def resolve_layout(value: str | int, layouts: dict[str, Any]) -> int | None:
    names = layouts.get("names")
    if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if 0 <= value < len(names) else None

    wanted = value.strip()
    if not wanted:
        return None

    for index, name in enumerate(names):
        if name == wanted:
            return index

    casefolded = wanted.casefold()
    exact = [index for index, name in enumerate(names) if name.casefold() == casefolded]
    if len(exact) == 1:
        return exact[0]

    prefix = [
        index
        for index, name in enumerate(names)
        if name.casefold().startswith(casefolded)
    ]
    if len(prefix) == 1:
        return prefix[0]

    return None


def apply_for_window(niri: Niri, config: Config, window: dict[str, Any] | None) -> None:
    if not window:
        return

    app_id = window.get("app_id")
    if not isinstance(app_id, str):
        app_id = ""
    title = window.get("title")
    if not isinstance(title, str):
        title = ""
    title = " ".join(title.split())
    value = config.target_for(app_id, title)
    if value is None:
        return

    layouts = niri.layouts()
    index = resolve_layout(value, layouts)
    if index is None:
        LOG.warning(
            "layout %r configured for %r is not in %r",
            value,
            app_id or "?",
            layouts.get("names") or [],
        )
        return

    current = layouts.get("current_idx")
    if current == index:
        return

    niri.switch_layout(index)
    names = layouts.get("names") or []
    if isinstance(current, int) and 0 <= current < len(names):
        current_name = names[current]
    else:
        current_name = current
    LOG.info(
        "focus %s (%s): %s -> %s",
        app_id or "?",
        title[:60] or "no title",
        current_name,
        names[index],
    )


USAGE = (
    "usage: niri-app-layouts [set-layout <name|index>]\n"
    "Without arguments, run the focus-watching daemon."
)


def parse_layout_arg(value: str) -> str | int:
    try:
        index = int(value)
    except ValueError:
        return value
    return index if index >= 0 else value


def set_layout_once(value: str | int) -> int:
    try:
        niri = Niri()
        layouts = niri.layouts()
        index = resolve_layout(value, layouts)
        if index is None:
            LOG.error("layout %r is not in %r", value, layouts.get("names") or [])
            return 1
        niri.switch_layout(index)
        return 0
    except Exception as exc:
        LOG.error("%s", exc)
        return 1


def run_daemon() -> int:
    watcher = ConfigWatcher(CONFIG_PATH)

    def handle_signal(signum: int, frame: Any) -> None:
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)

    retry_delay = 1.0
    failures = 0

    while True:
        stream: subprocess.Popen[str] | None = None
        connected = False
        try:
            niri = Niri()
            config = watcher.reload()
            apply_for_window(niri, config, niri.focused_window())

            stream = niri.event_stream()
            if stream.stdout is None:
                raise RuntimeError("niri event stream has no stdout")

            known_windows: set[Any] = set()

            for line in stream.stdout:
                line = line.strip()
                if not line:
                    continue
                if not connected:
                    connected = True
                    failures = 0
                    retry_delay = 1.0

                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    LOG.warning("ignoring malformed event: %s", line[:200])
                    continue

                snapshot = event.get("WindowsChanged")
                if isinstance(snapshot, dict):
                    windows = snapshot.get("windows")
                    if isinstance(windows, list):
                        known_windows = {
                            item.get("id")
                            for item in windows
                            if isinstance(item, dict) and item.get("id") is not None
                        }
                    continue

                closed = event.get("WindowClosed")
                if isinstance(closed, dict):
                    if closed.get("id") is not None:
                        known_windows.discard(closed.get("id"))
                    continue
                if isinstance(closed, int):
                    known_windows.discard(closed)
                    continue

                opened = event.get("WindowOpenedOrChanged")
                if isinstance(opened, dict):
                    window = opened.get("window")
                    if not isinstance(window, dict):
                        continue
                    window_id = window.get("id")
                    if window_id is None:
                        continue
                    is_new = window_id not in known_windows
                    known_windows.add(window_id)
                    # New windows open focused but niri does not always emit
                    # WindowFocusChanged for them; title changes are not new.
                    if is_new and window.get("is_focused") is True:
                        config = watcher.reload()
                        apply_for_window(niri, config, window)
                    continue

                focus = event.get("WindowFocusChanged")
                if not isinstance(focus, dict):
                    continue
                if focus.get("id") is None:
                    # Layer-shell surfaces (launcher, lock screen) are not windows.
                    continue

                config = watcher.reload()
                # Use the event's id instead of focused-window: right after a
                # new window is mapped, focused-window can still be stale.
                window = niri.window_by_id(focus.get("id"))
                if window is None:
                    LOG.debug("window %s from focus event not found", focus.get("id"))
                    continue
                if window.get("is_focused") is False:
                    continue
                apply_for_window(niri, config, window)

            returncode = stream.poll()
            if returncode not in (None, 0):
                raise RuntimeError(f"niri event stream exited with status {returncode}")
            if not connected:
                raise RuntimeError("niri event stream ended before sending any events")
            LOG.warning("niri event stream ended; reconnecting")
        except SystemExit:
            raise
        except Exception as exc:
            failures += 1
            if failures == 1:
                LOG.exception("niri connection failed; retrying in %.0fs", retry_delay)
            else:
                LOG.warning(
                    "niri connection failed (%s); retrying in %.0fs",
                    exc,
                    retry_delay,
                )
        finally:
            stop_process(stream)

        time.sleep(retry_delay)
        if failures:
            retry_delay = min(retry_delay * 2, 30.0)


def main() -> int:
    level_name = os.environ.get("NIRI_APP_LAYOUTS_LOG", "INFO").strip().upper()
    logging.basicConfig(
        level=getattr(logging, level_name, logging.INFO),
        format="%(asctime)s %(levelname)s %(message)s",
        stream=sys.stderr,
    )

    args = sys.argv[1:]
    if not args:
        return run_daemon()
    if args[0] in ("-h", "--help"):
        print(USAGE)
        return 0
    if args[0] == "set-layout" and len(args) == 2:
        return set_layout_once(parse_layout_arg(args[1]))
    print(USAGE, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
