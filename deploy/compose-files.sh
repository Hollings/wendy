#!/usr/bin/env bash
# Print the compose files a service must be deployed with, one per line.
#
# Usage: compose-files.sh CONTAINER REMOTE_DIR
#
# A container that already exists is redeployed with the files it was created
# from (Docker Compose records them in a label), so an overlay applied on the
# server, such as the brain viewer's on wendy-web, is never dropped by a deploy.
# With no container yet, the base file is used, plus the SSH overlay when the
# bot already runs with it.
#
# Stops with an error, before anything is changed, when a recorded file is gone
# or the container was not created from this checkout's base file.
#
# Runs on the server. deploy.sh pipes it over ssh, so it works before the
# checkout is installed there. DOCKER overrides the docker command for tests.
set -euo pipefail

die() { echo "compose-files: $*" >&2; exit 1; }

[[ $# -eq 2 ]] || die "usage: compose-files.sh CONTAINER REMOTE_DIR"
container=$1
root=${2%/}
docker=${DOCKER:-docker}
base=$root/deploy/docker-compose.yml
# Paid memory indexing is retired; its overlay must never be deployed again.
retired=docker-compose.memory.yml

recorded=$("$docker" inspect "$container" \
    --format '{{index .Config.Labels "com.docker.compose.project.config_files"}}' 2>/dev/null) || recorded=
[[ $recorded != '<no value>' ]] || recorded=

files=()
if [[ -n $recorded ]]; then
    IFS=, read -r -a files <<< "$recorded"
    found=0
    for file in "${files[@]}"; do
        [[ $file != "$base" ]] || found=1
    done
    [[ $found == 1 ]] || die "$container was created from $recorded, not from $base. Recreate it by hand, or remove it, then deploy again."
else
    files=("$base")
    if "$docker" inspect wendy --format '{{range .Mounts}}{{println .Destination}}{{end}}' 2>/dev/null |
            grep -qx /run/wendy-links; then
        files+=("$root/deploy/remote/compose.yml")
    fi
fi

selected=()
for file in "${files[@]}"; do
    if [[ ${file##*/} == "$retired" ]]; then
        echo "compose-files: leaving out the retired $file" >&2
        continue
    fi
    # The base file arrives with the upload on a first deploy; anything else must already be there.
    [[ -f $file || ( $file == "$base" && -z $recorded ) ]] ||
        die "$container needs $file, which does not exist on this host."
    selected+=("$file")
done
printf '%s\n' "${selected[@]}"
