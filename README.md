# niri-app-layouts

Per-application keyboard layout switching for [niri](https://github.com/YaLTeR/niri).

niri has no per-window layout option. This daemon listens to niri's IPC event
stream and switches the layout when focus moves to a matching window.

## Requirements

- niri with `msg` IPC (tested on 26.04)
- Python 3.11+
- systemd user session, or run the daemon manually

## Install

```sh
git clone https://github.com/zumik3-del/niri-app-layouts.git
cd niri-app-layouts
./install.sh
```

Installs to `~/.local/bin`, creates `~/.config/niri/app-layouts.toml` if
missing, and starts `niri-app-layouts.service`.

## Configure

`~/.config/niri/app-layouts.toml`:

```toml
default = "keep"

[apps]
kitty = "English (US)"
"org.telegram.desktop" = "Russian"
```

- `default`: `"keep"` or a layout for unmatched windows.
- Layout names from `niri msg keyboard-layouts`, or a zero-based index.
- Quote `app_id`s containing dots.
- Optional title regex rules, checked before `[apps]`:

```toml
[[rules]]
title = "^Telegram"
layout = "Russian"
```

Changes apply on the next focus change. Find app IDs with:

```sh
niri msg --json windows
```

## Manage

```sh
systemctl --user status niri-app-layouts
journalctl --user -u niri-app-layouts -f

niri-app-layouts set-layout "English (US)"  # switch once
```

## Uninstall

```sh
./uninstall.sh          # keeps config
./uninstall.sh --purge  # removes config too
```

## License

MIT
