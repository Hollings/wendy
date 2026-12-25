#!/bin/sh
# Run under the intended local account. The single-use code arrives on stdin.
set -eu
umask 077
base=https://wendy.monster/api/ssh
fail() { printf '%s\n' "$1" >&2; exit 1; }
post() { curl -q -fsS --max-time 48 -H 'Content-Type: text/plain' --data-binary @- "$base/$1"; }
IFS= read -r token
user=$(id -un)
[ "$(id -u)" != 0 ] || fail 'Run as the intended non-root SSH user without sudo.'
host=$(hostname -s)
if command -v tailscale >/dev/null 2>&1; then
    ip=$(tailscale ip -4 2>/dev/null | head -n 1)
    [ -z "$ip" ] || host=$ip
fi
key=/etc/ssh/ssh_host_ed25519_key.pub
[ -r "$key" ] || fail 'No public Ed25519 server key. Enable SSH or Remote Login first.'
read -r kind pin comment < "$key"
[ "$kind" = ssh-ed25519 ] || fail 'Expected an Ed25519 server key.'
dir=$HOME/.ssh
file=$dir/authorized_keys
[ ! -L "$dir" ] && [ ! -L "$file" ] || fail 'Linked SSH paths require manual setup.'
[ ! -e "$file" ] || [ -f "$file" ] || fail 'Not a regular authorized_keys file.'
printf 'Requesting Wendy access for %s on %s\n' "$user" "$host"
reply=$(printf '%s\n' "$token" "$user" "$host" "$kind" "$pin" | post prepare)
unset token
case "$reply" in ERROR*) fail "$reply" ;; esac
receipt=$(printf '%s\n' "$reply" | sed -n 1p)
public=$(printf '%s\n' "$reply" | sed -n 2p)
printf '%s\n' "$receipt" | grep -Eq '^[a-f0-9]{64}$' || fail 'Invalid setup receipt.'
printf '%s\n' "$public" | grep -Eq '^ssh-ed25519 [a-zA-Z0-9+/]{68} wendy-s-[a-f0-9]{10}$' || fail 'Invalid project public key.'
mkdir -p "$dir"
chmod 700 "$dir"
touch "$file"
chmod 600 "$file"
tmp=$(mktemp -d "$dir/.wendy.XXXXXXXX")
trap 'rm -f "$tmp/before" "$tmp/after"; rmdir "$tmp"' EXIT
cp "$file" "$tmp/before"
cp "$tmp/before" "$tmp/after"
printf '\n%s\n' "$public" >> "$tmp/after"
printf '\n%s\n' "$public" >> "$file"
result=$(printf '%s\n' "$receipt" | post finish) || result=$(printf '%s\n' "$receipt" | post finish) || result=''
if [ "$result" = OK ]; then
    printf 'Connected. Wendy will continue in chat.\n'
    exit 0
fi
if cmp -s "$file" "$tmp/after"; then
    cat "$tmp/before" > "$file"
else
    printf 'authorized_keys changed while checking. Remove this entry manually: %s\n' "$public" >&2
fi
case "$result" in ERROR*) fail "$result" ;; esac
fail 'Could not confirm the SSH connection. Check with Wendy before retrying.'
