#!/bin/sh
# Installs sindex on Linux for the current user, or updates it:
#
#   curl -LsSf https://raw.githubusercontent.com/igrowing/sindex/main/install.sh | sh
#
# It installs uv (https://docs.astral.sh/uv/) if it is missing, then the latest release of sindex, and starts the
# service. No sudo. To install a .whl file you already have: sh install.sh ./sindex-1.2.3-py3-none-any.whl
set -eu

REPO=https://github.com/igrowing/sindex

say() { printf '%s\n' "$*"; }
fail() { printf 'sindex was not installed: %s\n' "$*" >&2; exit 1; }

find_uv() {
    # the uv installer cannot change the PATH of this shell, so look where it puts the program as well
    if command -v uv; then return; fi
    for dir in "${XDG_BIN_HOME:-$HOME/.local/bin}" "$HOME/.local/bin" "$HOME/.cargo/bin"; do
        if [ -x "$dir/uv" ]; then printf '%s\n' "$dir/uv"; return; fi
    done
    return 1
}

# everything is in a function that the last line calls: a download that breaks off half way then runs nothing
main() {
    [ "$(uname -s)" = Linux ] || fail "this script is for Linux. For Windows see $REPO#install"
    [ "$(id -u)" -ne 0 ] || fail "run it as yourself, without sudo: the service belongs to one user"
    command -v curl >/dev/null || fail "curl is missing"
    systemctl --user show-environment >/dev/null 2>&1 || fail "it needs systemd user services (systemctl --user)"

    tmp=$(mktemp -d)
    trap 'rm -rf "$tmp"' EXIT

    wheel=${1:-}
    if [ -z "$wheel" ]; then
        # releases/latest leads to .../releases/tag/v<version>; the name of the file follows from the version
        page=$(curl -LsSf -o /dev/null -w '%{url_effective}' "$REPO/releases/latest") || fail "cannot reach $REPO"
        version=${page##*/tag/v}
        case $version in
            [0-9]*.[0-9]*) ;;
            *) fail "found no release at $REPO/releases" ;;
        esac
        wheel=$tmp/sindex-$version-py3-none-any.whl
        say "Downloading sindex $version"
        curl -LsSf -o "$wheel" "$REPO/releases/download/v$version/${wheel##*/}" ||
            fail "release $version has no file for Linux"
    fi
    [ -f "$wheel" ] || fail "there is no file $wheel"

    if ! uv=$(find_uv); then
        say "Installing uv"
        curl -LsSf -o "$tmp/uv.sh" https://astral.sh/uv/install.sh || fail "cannot download uv"
        sh "$tmp/uv.sh" || fail "the installer of uv failed"
        uv=$(find_uv) || fail "uv was installed but not found; open a new terminal and try again"
    fi

    "$uv" tool install --force --python 3.12 "$wheel" || fail "uv could not install it"
    sindex=$("$uv" tool dir --bin)/sindex
    first=yes
    [ ! -f "${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user/sindex.service" ] || first=no
    "$sindex" install --start || fail "the service could not be started"

    say ""
    if ! command -v sindex >/dev/null; then
        "$uv" tool update-shell || say "Add the folder ${sindex%/*} to your PATH."
        say "The command sindex works in terminals you open from now on."
    fi
    if [ "$first" = no ]; then
        say "sindex is updated and running again."
        return
    fi
    say "sindex is running and indexes your home folder. Choose other folders in Settings, What to index."
    if [ -n "${DISPLAY:-}${WAYLAND_DISPLAY:-}" ]; then
        "$sindex" ui || say "Open the search page with: sindex ui"
    else
        say "Open the search page with: sindex ui"
    fi
}

main "$@"
