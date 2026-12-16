#!/bin/sh
# Install or upgrade Wippen under the current user account.
set -eu

uv_version=0.13.10
version=${WIPPEN_VERSION:-}
case "$version" in
    '') requirement=wippen ;;
    *[!0-9A-Za-z.+!_-]*|[!0-9]*)
        printf '%s\n' 'WIPPEN_VERSION must be an exact version, such as 0.1.0b2.' >&2
        exit 1 ;;
    *) requirement="wippen==$version" ;;
esac

installer=
marker_temp=
cleanup() {
    if [ -n "$installer" ]; then rm -f "$installer"; fi
    if [ -n "$marker_temp" ]; then rm -f "$marker_temp"; fi
}
trap cleanup EXIT
trap 'exit 1' HUP INT TERM

if command -v uv >/dev/null 2>&1; then
    uv=$(command -v uv)
else
    uv_home="${XDG_BIN_HOME:-$HOME/.local/bin}"
    uv="$uv_home/uv"
    if [ ! -x "$uv" ]; then
        installer=$(mktemp)
        curl -fsSL "https://astral.sh/uv/$uv_version/install.sh" -o "$installer"
        UV_UNMANAGED_INSTALL="$uv_home" sh "$installer"
    fi
    PATH="$uv_home:$PATH"
    export PATH
fi

# Take a pre-release only while no stable release satisfies the requirement: uv keeps
# this choice for later upgrades, so "allow" would track betas after a stable release.
"$uv" tool install --no-config --default-index https://pypi.org/simple \
    --upgrade --managed-python --python 3.13 --prerelease if-necessary "$requirement"
tool_root=$("$uv" tool dir)
marker_temp=$(mktemp "$tool_root/.wippen-install.XXXXXX")
printf '%s\n' 'wippen-installer-v1' "$requirement" > "$marker_temp"
mv -f "$marker_temp" "$tool_root/.wippen-install"
marker_temp=
"$uv" tool update-shell

if [ "$(uname -s)" = Linux ] && [ ! -x /usr/bin/bwrap ]; then
    if command -v apt-get >/dev/null 2>&1; then
        package='sudo apt install bubblewrap'
    elif command -v dnf >/dev/null 2>&1; then
        package='sudo dnf install bubblewrap'
    elif command -v pacman >/dev/null 2>&1; then
        package='sudo pacman -S bubblewrap'
    elif command -v zypper >/dev/null 2>&1; then
        package='sudo zypper install bubblewrap'
    elif command -v apk >/dev/null 2>&1; then
        package='sudo apk add bubblewrap'
    else
        package='install the bubblewrap package with your distribution package manager'
    fi
    printf '%s\n' "Wippen will report that /usr/bin/bwrap is missing at startup. To enable confined tools: $package."
fi

printf '%s\n' 'Open a new terminal if needed, then run wippen to open provider settings.'
