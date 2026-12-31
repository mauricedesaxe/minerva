#!/bin/sh
# Git runs this to sign in. It answers for one host over HTTPS only, so a clone from anywhere else
# never receives the token.
set -eu
[ "${1:-}" = get ] && [ -n "${LAZAR_LIBRARY_GIT_TOKEN:-}" ] || exit 0
protocol='' host=''
while IFS='=' read -r name value; do
    case "$name" in
        protocol) protocol=$value ;;
        host) host=$value ;;
    esac
done
if [ "$protocol" = https ] && [ "$host" = "${LAZAR_LIBRARY_GIT_HOST:-github.com}" ]; then
    # The hosts that sign in with a token accept any name beside it.
    printf 'username=x-access-token\npassword=%s\n' "$LAZAR_LIBRARY_GIT_TOKEN"
fi
