#!/bin/sh
# One controller-owned SSH transport per attempt. The operator owns /target.
set -eu
case "$1" in
    tailnet|host-tailnet) config=/app/deploy/remote/tailnet.conf ;;
    direct)  config=/app/deploy/remote/client.conf ;;
    *) exit 2 ;;
esac

# On failure, share only a diagnostic category, never the address or SSH output.
umask 077
link=/run/wendy-link
if ! ssh -MNf -F "$config" -S "$link/master" wendy-remote; then
    echo unavailable > "$link/status"
    exit 1
fi
# EOF from the controller stops this whole container and its master. The
# absolute limit also bounds orphaned connections if the Docker client dies.
exec timeout 6h cat >/dev/null
