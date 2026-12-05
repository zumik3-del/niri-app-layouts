#!/usr/bin/env sh
set -eu

info() { printf '%s\n' "$*"; }
die() { printf 'error: %s\n' "$*" >&2; exit 1; }

[ -n "${HOME:-}" ] || die "HOME is not set"

if [ "$(id -u)" -eq 0 ]; then
    die "run this script as your desktop user, not as root"
fi

bin_file="$HOME/.local/bin/niri-app-layouts"
config_dir="${XDG_CONFIG_HOME:-$HOME/.config}"
config_file="$config_dir/niri/app-layouts.toml"
service_file="$config_dir/systemd/user/niri-app-layouts.service"

if command -v systemctl >/dev/null 2>&1; then
    systemctl --user disable --now niri-app-layouts.service 2>/dev/null || true
fi

rm -f "$service_file" "$bin_file"
rm -f "$config_dir/systemd/user/graphical-session.target.wants/niri-app-layouts.service"
info "Removed $bin_file and $service_file"

if command -v systemctl >/dev/null 2>&1; then
    systemctl --user daemon-reload 2>/dev/null || true
fi

if [ "${1:-}" = "--purge" ]; then
    rm -f "$config_file"
    info "Removed config: $config_file"
else
    info "Kept config: $config_file (use --purge to remove it)"
fi
