#!/usr/bin/env bash
# Installs the CuraMCPServer plugin into a Cura data folder on Linux (and macOS).
#
# Cura keeps plugins per version in:
#   Linux (AppImage / packages)  ${XDG_DATA_HOME:-~/.local/share}/cura/<version>/plugins
#   Linux (Flatpak)              ~/.var/app/com.ultimaker.cura/data/cura/<version>/plugins
#   macOS                        ~/Library/Application Support/cura/<version>/plugins
#
# Without --version the newest version folder found is used. Restart Cura afterwards.
#
# Usage:
#   ./install.sh                     # newest Cura version found
#   ./install.sh --version 5.14      # a specific version
#   ./install.sh --flatpak           # only consider the Flatpak install
#   ./install.sh --version 5.14 --uninstall
set -euo pipefail

usage() {
    sed -n '2,15p' "$0" | sed 's/^# \{0,1\}//'
}

want_version=""
uninstall=0
only_flatpak=0
while [ $# -gt 0 ]; do
    case "$1" in
        -v|--version) want_version="${2:-}"; shift 2 ;;
        --version=*) want_version="${1#*=}"; shift ;;
        --flatpak) only_flatpak=1; shift ;;
        -u|--uninstall) uninstall=1; shift ;;
        -h|--help) usage; exit 0 ;;
        *) echo "Unknown option: $1" >&2; usage >&2; exit 2 ;;
    esac
done

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source_dir="$script_dir/CuraMCPServer"
[ -d "$source_dir" ] || { echo "Can't find $source_dir" >&2; exit 1; }

# Candidate roots, in order of preference when versions tie.
roots=()
case "$(uname -s)" in
    Darwin)
        roots+=("$HOME/Library/Application Support/cura")
        ;;
    *)
        if [ "$only_flatpak" -eq 0 ]; then
            roots+=("${XDG_DATA_HOME:-$HOME/.local/share}/cura")
        fi
        roots+=("$HOME/.var/app/com.ultimaker.cura/data/cura")
        ;;
esac

# Collect "<version>\t<root>" for every version folder that exists.
found=""
for root in "${roots[@]}"; do
    [ -d "$root" ] || continue
    for dir in "$root"/*/; do
        name="$(basename "$dir")"
        if [[ "$name" =~ ^[0-9]+\.[0-9]+$ ]]; then
            found+="$name"$'\t'"$root"$'\n'
        fi
    done
done

if [ -z "$found" ]; then
    echo "No Cura data folder found in:" >&2
    printf '  %s\n' "${roots[@]}" >&2
    echo "Start Cura once so it creates its folders, then run this script again." >&2
    exit 1
fi

if [ -n "$want_version" ]; then
    match="$(printf '%s' "$found" | awk -F'\t' -v v="$want_version" '$1 == v { print; exit }')"
    if [ -z "$match" ]; then
        echo "No data folder for Cura $want_version. Found: $(printf '%s' "$found" | cut -f1 | sort -uV | tr '\n' ' ')" >&2
        echo "Start Cura $want_version once so it creates the folder." >&2
        exit 1
    fi
else
    # Highest version wins; among equal versions keep the first root (native before Flatpak).
    match="$(printf '%s' "$found" | awk -F'\t' '{ print NR "\t" $0 }' | sort -t$'\t' -k2,2V -k1,1nr | tail -n 1 | cut -f2-)"
fi

version="$(printf '%s' "$match" | cut -f1)"
root="$(printf '%s' "$match" | cut -f2)"
data_dir="$root/$version"
plugin_dir="$data_dir/plugins/CuraMCPServer"

rm -rf "$plugin_dir"
if [ "$uninstall" -eq 1 ]; then
    echo "Removed the plugin from $plugin_dir. Restart Cura."
    exit 0
fi

mkdir -p "$plugin_dir"
cp "$source_dir"/*.py "$source_dir"/plugin.json "$plugin_dir"/
# Printer connections and accessories live in a package of their own.
mkdir -p "$plugin_dir/printers"
cp "$source_dir"/printers/*.py "$plugin_dir/printers"/
chmod +x "$plugin_dir/cura_mcp_bridge.py"

echo "Installed CuraMCPServer into $plugin_dir"
echo "Restart Cura $version. The server listens on http://127.0.0.1:7789/mcp"
echo "Log: $data_dir/cura.log"
case "$root" in
    *"/.var/app/"*)
        echo "Flatpak note: Cura can only open models in folders the sandbox can see (usually your home folder)."
        ;;
esac
