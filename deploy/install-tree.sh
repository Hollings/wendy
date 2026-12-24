#!/usr/bin/env bash
# Install an extracted release tree over the live checkout, in place.
#
# Usage: install-tree.sh STAGING TARGET [SERVER_ONLY_PATH...]
#
# Copies STAGING over TARGET, then prunes what the release no longer carries.
# Nothing is removed wholesale, so a directory bind-mounted into a running
# container (config/) keeps its inode.
#
# SERVER_ONLY paths are relative to TARGET and belong to the host (restore
# snapshots, host overlays, env files). They are never deleted or replaced,
# even when the release carries a path of the same name.
#
# Run as root on the server. deploy.sh is the only intended caller.
set -euo pipefail

die() { echo "install-tree: $*" >&2; exit 2; }

# Sets REPLY to link, dir, file or none without forking.
kind() {
    if [[ -L $1 ]]; then REPLY=link
    elif [[ -d $1 ]]; then REPLY=dir
    elif [[ -e $1 ]]; then REPLY=file
    else REPLY=none
    fi
}

[[ $# -ge 2 ]] || die "usage: install-tree.sh STAGING TARGET [SERVER_ONLY_PATH...]"
[[ -d $1 ]] || die "no staging directory: $1"
mkdir -p -- "$2"
staging=$(cd -- "$1" && pwd)
target=$(cd -- "$2" && pwd)
shift 2
[[ $staging != "$target" ]] || die "STAGING and TARGET must differ"

# Check every server-only path before anything changes.
keep=(-false)   # find tests that match each server-only path
skip=()         # find tests that exclude each one and everything beneath it
for path in "$@"; do
    path=${path%/}
    case $path in
        '' | /* | . | .. | ../* | */.. | */../* | *[][*?\\]*) die "bad server-only path: $path" ;;
    esac
    # A release may not turn a directory that holds a server-only path into a file.
    parent=$path
    while [[ $parent == */* ]]; do
        parent=${parent%/*}
        kind "$staging/$parent"
        [[ $REPLY == dir || $REPLY == none ]] ||
            die "the release replaces directory $parent, which holds server-only $path"
    done
    keep+=(-o -path "./$path")
    skip+=(! -path "./$path" ! -path "./$path/*")
done

# The server's copy wins: drop the release's version of a server-only path.
for path in "$@"; do
    path=${path%/}
    kind "$staging/$path"
    if [[ $REPLY != none ]]; then
        echo "    Keeping the server's $path (the release's copy is ignored)"
        rm -rf -- "$staging/$path"
    fi
done

# A path that changed kind (file, directory, link) cannot be copied over; clear the old one first.
(cd -- "$staging" && find . -mindepth 1 -print0) | while IFS= read -r -d '' path; do
    kind "$staging/$path"
    new=$REPLY
    kind "$target/$path"
    if [[ $REPLY != none && ($REPLY != "$new" || $new == link) ]]; then
        rm -rf -- "${target:?}/$path"
    fi
done

cp -a -- "$staging/." "$target/"

# Prune files the release no longer carries.
(cd -- "$target" && find . \( "${keep[@]}" \) -prune -o ! -type d -print0) | while IFS= read -r -d '' path; do
    kind "$staging/$path"
    if [[ $REPLY == none ]]; then
        echo "    Pruned ${path#./}"
        rm -f -- "${target:?}/$path"
    fi
done

# Then the directories that pruning emptied. Directories the release ships stay, even when empty.
(cd -- "$target" && find . -mindepth 1 -depth -type d ${skip[@]+"${skip[@]}"} -print0) |
    while IFS= read -r -d '' path; do
        [[ -d $staging/$path ]] || rmdir -- "$target/$path" 2>/dev/null || true
    done
