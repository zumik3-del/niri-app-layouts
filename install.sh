#!/usr/bin/env sh
set -eu

info() { printf '%s\n' "$*"; }
die() { printf 'error: %s\n' "$*" >&2; exit 1; }

[ -n "${HOME:-}" ] || die "HOME is not set"

if [ "$(id -u)" -eq 0 ]; then
    die "run this script as your desktop user, not as root"
fi

repo_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
bin_dir="$HOME/.local/bin"
config_dir="${XDG_CONFIG_HOME:-$HOME/.config}"
niri_config_dir="$config_dir/niri"
service_dir="$config_dir/systemd/user"
bin_file="$bin_dir/niri-app-layouts"
config_file="$niri_config_dir/app-layouts.toml"
service_file="$service_dir/niri-app-layouts.service"

command -v niri >/dev/null 2>&1 || die "niri was not found in PATH"
command -v python3 >/dev/null 2>&1 || die "python3 was not found in PATH"
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' \
    || die "Python 3.11 or newer is required"

[ -f "$repo_dir/niri-app-layouts.py" ] || die "niri-app-layouts.py is missing; run this script from the repository"
[ -f "$repo_dir/config/app-layouts.toml" ] || die "config/app-layouts.toml is missing"
[ -f "$repo_dir/systemd/niri-app-layouts.service" ] || die "systemd/niri-app-layouts.service is missing"

mkdir -p "$bin_dir" "$niri_config_dir" "$service_dir"

install -m 755 "$repo_dir/niri-app-layouts.py" "$bin_file"
info "Installed $bin_file"

if [ -e "$config_file" ]; then
    info "Keeping existing config: $config_file"
else
    install -m 644 "$repo_dir/config/app-layouts.toml" "$config_file"
    info "Installed config: $config_file"
fi

install -m 644 "$repo_dir/systemd/niri-app-layouts.service" "$service_file"
info "Installed $service_file"

if command -v systemctl >/dev/null 2>&1; then
    if systemctl --user daemon-reload 2>/dev/null \
        && systemctl --user enable niri-app-layouts.service \
        && systemctl --user restart niri-app-layouts.service; then
        info "Service enabled and started."
        info "Status: systemctl --user status niri-app-layouts.service"
    else
        info "Could not enable the user service automatically."
        info "Start it manually: $bin_file"
    fi
else
    info "systemd was not found. Start the daemon manually: $bin_file"
fi

info "Edit $config_file, then focus a window to apply changes."
