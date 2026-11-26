#!/bin/sh
set -eu

script_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
project_dir=$(dirname "$script_dir")
source_app=${1:-}
if [ -z "$source_app" ] || [ ! -d "$source_app/Contents" ]; then
    echo "Usage: $0 /absolute/path/to/built/IINA.app" >&2
    exit 1
fi
source_app=$(CDPATH= cd -- "$source_app" && pwd)
version=$(/usr/libexec/PlistBuddy -c 'Print :StopAndGoIntegrationVersion' "$source_app/Contents/Info.plist" 2>/dev/null || true)
fork=$(/usr/libexec/PlistBuddy -c 'Print :StopAndGoFork' "$source_app/Contents/Info.plist" 2>/dev/null || true)
if [ "$version" != 1 ] || [ "$fork" != 'koushik255/iina' ]; then
    echo "This app is not the StopAndGo-enabled koushik255/iina fork. Build that fork first." >&2
    exit 1
fi
/usr/bin/codesign --verify --deep --strict "$source_app"

config_root="${XDG_CONFIG_HOME:-$HOME/.config}"
config_dir="$config_root/stopandgo"
destination="$HOME/Applications/IINA StopAndGo.app"
launcher="$HOME/Applications/IINA Library.app"
mkdir -p "$config_dir" "$HOME/Applications"
chmod 700 "$config_dir"
for config in stopandgo clip-last; do
    if [ ! -f "$config_dir/$config.conf" ]; then
        if [ -f "$config_root/mpv/script-opts/$config.conf" ]; then
            install -m 0600 "$config_root/mpv/script-opts/$config.conf" "$config_dir/$config.conf"
        else
            install -m 0600 "$project_dir/config/$config.conf.example" "$config_dir/$config.conf"
            echo "Created $config_dir/$config.conf; configure your server before opening IINA."
        fi
    fi
done

if [ "$source_app" != "$destination" ]; then
    if [ -e "$destination" ]; then
        backup_dir=$(mktemp -d "$HOME/Applications/IINA-StopAndGo-backup.XXXXXX")
        mv "$destination" "$backup_dir/IINA StopAndGo.app"
        echo "Previous IINA build preserved at $backup_dir/IINA StopAndGo.app"
    fi
    /usr/bin/ditto "$source_app" "$destination"
fi
mkdir -p "$launcher/Contents/MacOS" "$launcher/Contents/Resources"
install -m 0644 "$script_dir/iina-app-template/Info.plist" "$launcher/Contents/Info.plist"
install -m 0755 "$script_dir/iina-app-template/IINALibrary" "$launcher/Contents/MacOS/IINALibrary"
if [ -f "$destination/Contents/Resources/AppIcon.icns" ]; then
    install -m 0644 "$destination/Contents/Resources/AppIcon.icns" "$launcher/Contents/Resources/icon.icns"
fi
/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister -f "$destination" -f "$launcher"
/usr/bin/mdimport "$launcher" >/dev/null 2>&1 || true
echo "Installed IINA Library. Existing mpv apps, scripts and settings were preserved."
echo "Open $launcher to use the native IINA client."
