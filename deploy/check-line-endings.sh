#!/usr/bin/env bash
# Fail when a script in the checkout would not run on Linux.
#
# Usage: check-line-endings.sh [ROOT]
#
# A script saved with Windows line endings has an interpreter line that ends in
# a carriage return ("#!/usr/bin/env python3\r"), and Linux cannot find that
# interpreter; a carriage return further down breaks a shell script the same
# way. Lists every file under ROOT that starts with "#!" and contains one, and
# exits 1. Uses shell builtins only, so it behaves the same under Git Bash,
# macOS and Linux (grep strips or keeps carriage returns depending on the port).
set -euo pipefail

root=${1:-.}
cr=$'\r'
found=0

# True when any line of the file ends in a carriage return.
has_crlf() {
    local line
    while IFS= read -r line || [[ -n $line ]]; do
        [[ $line != *"$cr" ]] || return 0
    done < "$1"
    return 1
}

while IFS= read -r -d '' file; do
    first=
    IFS= read -r first < "$file" 2>/dev/null || true
    if [[ $first == '#!'* ]] && has_crlf "$file"; then
        [[ $found == 1 ]] || echo "Scripts with Windows (CRLF) line endings, which would not run on the server:" >&2
        echo "    ${file#"$root"/}" >&2
        found=1
    fi
done < <(find "$root" \( -name node_modules -o -name .git -o -name .beads -o -name __pycache__ \
    -o -name .venv -o -name venv -o -name .claude -o -name .runtime \) -prune -o -type f -print0)
[[ $found == 0 ]] || { echo "Convert them to LF, then try again." >&2; exit 1; }
