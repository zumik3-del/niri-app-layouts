#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Switch the niri keyboard layout based on the focused window's app_id."""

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

LayoutValue = str | int
Window = dict[str, Any]

NIRI = shutil.which("niri") or "/usr/bin/niri"
CONFIG_HOME = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config"))
CONFIG_PATH = CONFIG_HOME / "niri" / "app-layouts.toml"

LOG = logging.getLogger("niri-app-layouts")


@dataclass(frozen=True)
class Rule:
    layout: LayoutValue
    app_id: re.Pattern[str] | None = None
    title: re.Pattern[str] | None = None


@dataclass
class Config:
    apps: dict[str, LayoutValue] = field(default_factory=dict)
    rules: list[Rule] = field(default_factory=list)
    default: LayoutValue | None = None
    lock_layout: LayoutValue | None = None
    _apps_casefold: dict[str, LayoutValue] = field(init=False, repr=False)

    def __post_init__(self) -> None:
        self._apps_casefold = {
            name.casefold(): value for name, value in self.apps.items()
        }

    def target_for(self, app_id: str, title: str) -> LayoutValue | None:
        for rule in self.rules:
            if rule.app_id is not None and not rule.app_id.search(app_id):
                continue
            if rule.title is not None and not rule.title.search(title):
                continue
            return rule.layout

        value = self.apps.get(app_id)
        if value is None:
            value = self._apps_casefold.get(app_id.casefold())
        return value if value is not None else self.default


@dataclass(frozen=True)
class LayoutResult:
    names: list[str]
    index: int | None
    previous: LayoutValue | None = None
    changed: bool = False


def _is_layout_value(value: Any) -> bool:
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return value >= 0
    return isinstance(value, str) and bool(value.strip())


def _parse_apps(raw: Any) -> dict[str, LayoutValue]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("apps: expected a table")

    apps: dict[str, LayoutValue] = {}
    seen: dict[str, str] = {}
    for name, value in raw.items():
        key = str(name)
        if not key.strip():
            raise ValueError("apps: empty app_id")
        if key != key.strip():
            raise ValueError(f"apps.{key!r}: leading or trailing whitespace")
        folded = key.casefold()
        if folded in seen:
            raise ValueError(
                f"apps: {seen[folded]!r} and {key!r} differ only by letter case"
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
        seen[folded] = key
    return apps


def _parse_rules(raw: Any) -> list[Rule]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValueError("rules: expected an array of tables")

    rules: list[Rule] = []
    for index, item in enumerate(raw):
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
    return rules


def _parse_default(raw: Any) -> LayoutValue | None:
    if isinstance(raw, str) and raw.strip().casefold() == "keep":
        return None
    if raw is not None and not _is_layout_value(raw):
        raise ValueError('default: expected a layout name, an index, or "keep"')
    return raw


def _parse_lock_layout(raw: Any) -> LayoutValue | None:
    if raw is None:
        return None
    if not _is_layout_value(raw):
        raise ValueError("lock_layout: expected a layout name or index")
    return raw


def load_config(path: Path) -> Config:
    with path.open("rb") as handle:
        data = tomllib.load(handle)

    unknown = sorted(set(data) - {"default", "lock_layout", "apps", "rules"})
    if unknown:
        raise ValueError(f"unknown top-level key(s): {', '.join(unknown)}")

    return Config(
        apps=_parse_apps(data.get("apps")),
        rules=_parse_rules(data.get("rules")),
        default=_parse_default(data.get("default")),
        lock_layout=_parse_lock_layout(data.get("lock_layout")),
    )


class ConfigWatcher:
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
            "loaded %s: %d app rule(s), %d title rule(s), default=%r, lock_layout=%r",
            self.path,
            len(config.apps),
            len(config.rules),
            config.default,
            config.lock_layout,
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


def _error_text(result: subprocess.CompletedProcess[str]) -> str:
    return result.stderr.strip() or result.stdout.strip() or "unknown error"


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
            raise RuntimeError(f"{NIRI} {' '.join(args)}: {_error_text(result)}")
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

    def window_by_id(self, window_id: Any) -> Window | None:
        data = self.json("msg", "--json", "windows")
        if not isinstance(data, list):
            return None
        for window in data:
            if isinstance(window, dict) and window.get("id") == window_id:
                return window
        return None

    def focused_window(self) -> Window | None:
        result = self.run("msg", "--json", "focused-window")
        if result.returncode != 0:
            LOG.debug("focused-window failed: %s", _error_text(result))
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
            raise RuntimeError(f"switch-layout {index}: {_error_text(result)}")

    def event_stream(self) -> subprocess.Popen[str]:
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


def resolve_layout(value: LayoutValue, names: list[str]) -> int | None:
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

    folded = wanted.casefold()
    exact = [index for index, name in enumerate(names) if name.casefold() == folded]
    if len(exact) == 1:
        return exact[0]

    prefix = [
        index for index, name in enumerate(names) if name.casefold().startswith(folded)
    ]
    return prefix[0] if len(prefix) == 1 else None


def switch_to_layout(niri: Niri, value: LayoutValue) -> LayoutResult:
    layouts = niri.layouts()
    names = layouts.get("names")
    if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
        names = []

    index = resolve_layout(value, names)
    if index is None:
        return LayoutResult(names, None)

    previous_index = layouts.get("current_idx")
    changed = previous_index != index
    if changed:
        niri.switch_layout(index)

    if isinstance(previous_index, int) and 0 <= previous_index < len(names):
        previous: LayoutValue | None = names[previous_index]
    else:
        previous = previous_index
    return LayoutResult(names, index, previous, changed)


def window_info(window: Window | None) -> tuple[str, str] | None:
    if not window:
        return None
    app_id = window.get("app_id")
    title = window.get("title")
    return (
        app_id if isinstance(app_id, str) else "",
        " ".join(title.split()) if isinstance(title, str) else "",
    )


def apply_for_window(niri: Niri, config: Config, window: Window | None) -> None:
    info = window_info(window)
    if info is None:
        return

    app_id, title = info
    value = config.target_for(app_id, title)
    if value is None:
        return

    result = switch_to_layout(niri, value)
    if result.index is None:
        LOG.warning(
            "layout %r configured for %r is not in %r",
            value,
            app_id or "?",
            result.names,
        )
        return

    if result.changed:
        LOG.info(
            "focus %s (%s): %s -> %s",
            app_id or "?",
            title[:60] or "no title",
            result.previous,
            result.names[result.index],
        )


class FocusSession:
    def __init__(self, niri: Niri, watcher: ConfigWatcher) -> None:
        self.niri = niri
        self.watcher = watcher
        self.known_windows: set[Any] = set()

    def handle(self, event: Any) -> None:
        if not isinstance(event, dict):
            return
        if "WindowsChanged" in event:
            self._load_windows(event["WindowsChanged"])
        elif "WindowClosed" in event:
            self._forget_window(event["WindowClosed"])
        elif "WindowOpenedOrChanged" in event:
            self._opened(event["WindowOpenedOrChanged"])
        elif "WindowFocusChanged" in event:
            self._focused(event["WindowFocusChanged"])

    def _apply(self, window: Window) -> None:
        config = self.watcher.reload()
        apply_for_window(self.niri, config, window)

    def _load_windows(self, payload: Any) -> None:
        if not isinstance(payload, dict):
            return
        windows = payload.get("windows")
        if isinstance(windows, list):
            self.known_windows = {
                item.get("id")
                for item in windows
                if isinstance(item, dict) and item.get("id") is not None
            }

    def _forget_window(self, payload: Any) -> None:
        if isinstance(payload, dict):
            window_id = payload.get("id")
        elif isinstance(payload, int):
            window_id = payload
        else:
            return
        if window_id is not None:
            self.known_windows.discard(window_id)

    def _opened(self, payload: Any) -> None:
        if not isinstance(payload, dict):
            return
        window = payload.get("window")
        if not isinstance(window, dict):
            return
        window_id = window.get("id")
        if window_id is None:
            return

        is_new = window_id not in self.known_windows
        self.known_windows.add(window_id)
        # niri may not send WindowFocusChanged for a newly opened window.
        if is_new and window.get("is_focused") is True:
            self._apply(window)

    def _focused(self, payload: Any) -> None:
        if not isinstance(payload, dict) or payload.get("id") is None:
            return
        window = self.niri.window_by_id(payload.get("id"))
        if window is None or window.get("is_focused") is False:
            return
        self._apply(window)


USAGE = (
    "usage: niri-app-layouts [set-layout <name|index> | apply | lock | unlock]\n"
    "Without arguments, run the focus-watching daemon.\n"
    "apply re-applies the rules for the currently focused window.\n"
    "lock remembers the current layout and switches to lock_layout.\n"
    "unlock restores the remembered layout."
)


def parse_layout_arg(value: str) -> LayoutValue:
    try:
        return int(value)
    except ValueError:
        return value


def set_layout_once(value: LayoutValue) -> int:
    try:
        result = switch_to_layout(Niri(), value)
    except Exception as exc:
        LOG.error("%s", exc)
        return 1
    if result.index is None:
        LOG.error("layout %r is not in %r", value, result.names)
        return 1
    return 0


def apply_once() -> int:
    try:
        niri = Niri()
        config = ConfigWatcher(CONFIG_PATH).reload()
        apply_for_window(niri, config, niri.focused_window())
    except Exception as exc:
        LOG.error("%s", exc)
        return 1
    return 0


def _state_path() -> Path:
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    if runtime:
        return Path(runtime) / "niri-app-layouts.lock-layout"
    return Path("/tmp") / f"niri-app-layouts-{os.getuid()}.lock-layout"


def _saved_layout() -> str | None:
    path = _state_path()
    try:
        name = path.read_text().strip()
    except FileNotFoundError:
        return None
    except OSError as exc:
        LOG.warning("cannot read saved layout %s: %s", path, exc)
        return None
    return name or None


def _save_layout(name: str) -> None:
    path = _state_path()
    if path.exists():
        return
    try:
        path.write_text(f"{name}\n")
    except OSError as exc:
        LOG.warning("cannot save current layout to %s: %s", path, exc)


def _clear_saved_layout() -> None:
    path = _state_path()
    try:
        path.unlink()
    except FileNotFoundError:
        pass
    except OSError as exc:
        LOG.warning("cannot remove saved layout %s: %s", path, exc)


def _remember_current_layout(niri: Niri) -> None:
    if _state_path().exists():
        return
    layouts = niri.layouts()
    names = layouts.get("names")
    current = layouts.get("current_idx")
    if (
        not isinstance(names, list)
        or not isinstance(current, int)
        or not 0 <= current < len(names)
    ):
        LOG.warning(
            "cannot determine the current layout; unlock will re-apply window rules"
        )
        return
    _save_layout(names[current])


def lock_once() -> int:
    try:
        niri = Niri()
        config = ConfigWatcher(CONFIG_PATH).reload()
        if config.lock_layout is None:
            LOG.warning("lock_layout is not configured; keeping the current layout")
            return 1

        _remember_current_layout(niri)
        result = switch_to_layout(niri, config.lock_layout)
        if result.index is None:
            _clear_saved_layout()
            LOG.error("lock_layout %r is not in %r", config.lock_layout, result.names)
            return 1
    except Exception as exc:
        LOG.error("%s", exc)
        return 1
    return 0


def unlock_once() -> int:
    try:
        niri = Niri()
        saved = _saved_layout()
        if saved is not None:
            result = switch_to_layout(niri, saved)
            if result.index is not None:
                _clear_saved_layout()
                return 0
            LOG.warning(
                "saved layout %r is not in %r; applying window rules",
                saved,
                result.names,
            )
            _clear_saved_layout()

        config = ConfigWatcher(CONFIG_PATH).reload()
        apply_for_window(niri, config, niri.focused_window())
    except Exception as exc:
        LOG.error("%s", exc)
        return 1
    return 0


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

            session = FocusSession(niri, watcher)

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
                session.handle(event)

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
    if args[0] == "apply" and len(args) == 1:
        return apply_once()
    if args[0] == "lock" and len(args) == 1:
        return lock_once()
    if args[0] == "unlock" and len(args) == 1:
        return unlock_once()
    print(USAGE, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
