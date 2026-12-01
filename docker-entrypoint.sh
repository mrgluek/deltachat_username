#!/bin/sh
# Versions up to 1.18 ran as root, so ./data and the account directory on the host belong to root.
# On the first start of this version they are handed to the unprivileged user "app"; after that
# nothing is changed. The bot itself never runs as root: setpriv drops to "app" before exec.
set -e

if [ "$(id -u)" = "0" ]; then
    app_uid=$(id -u app)
    app_gid=$(id -g app)
    chmod 700 /app/data 2>/dev/null || true
    for dir in /app/data /home/app/.config/usernamebot; do
        if [ -d "$dir" ] && [ "$(stat -c %u "$dir")" != "$app_uid" ]; then
            echo "Handing $dir to the app user (first start after an upgrade from a root version)..."
            chown -R "$app_uid:$app_gid" "$dir"
        fi
    done
    exec setpriv --reuid="$app_uid" --regid="$app_gid" --init-groups "$@"
fi
exec "$@"
