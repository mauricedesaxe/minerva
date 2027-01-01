#!/bin/sh
# Git runs this to sign in. It answers for one host over HTTPS only, so a clone from anywhere else
# never receives the token.
set -eu
token=${MINERVA_GIT_TOKEN:-${LAZAR_LIBRARY_GIT_TOKEN:-}}
host_name=${MINERVA_GIT_HOST:-${LAZAR_LIBRARY_GIT_HOST:-github.com}}
[ "${1:-}" = get ] && [ -n "$token" ] || exit 0
protocol='' host=''
while IFS='=' read -r name value; do
    case "$name" in
        protocol) protocol=$value ;;
        host) host=$value ;;
    esac
done
if [ "$protocol" = https ] && [ "$host" = "$host_name" ]; then
    # The hosts that sign in with a token accept any name beside it.
    printf 'username=x-access-token\npassword=%s\n' "$token"
fi
