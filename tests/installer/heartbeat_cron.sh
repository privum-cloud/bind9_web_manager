#!/bin/bash
# install_heartbeat_cron() from install.sh, run against a fake crontab under the
# installer's own `set -e`: fresh host, upgrade, re-run, and an unwritable crontab.
# No root needed and nothing on the host is touched.
cd "$(dirname "$0")/../.." || exit 1
# shellcheck source=../../install.sh
source ./install.sh    # defines the functions only; main runs only when executed

T=$(mktemp -d)
trap 'rm -rf "$T"' EXIT
CRONTAB_FILE="$T/crontab"
CRONTAB_WRITABLE=1

# Same contract as the real command: -l fails when there is no crontab yet,
# "-" reads all of stdin and only then replaces the crontab (both ends of the
# installer's pipeline run at once, so writing in place would race the read).
crontab() {
    case "$1" in
        -l) if [ -f "$CRONTAB_FILE" ]; then cat "$CRONTAB_FILE"; else echo "no crontab for root" >&2; return 1; fi ;;
        -)  if [ "$CRONTAB_WRITABLE" = 1 ]; then cat > "$CRONTAB_FILE.new" && mv "$CRONTAB_FILE.new" "$CRONTAB_FILE"
            else cat > /dev/null; echo "crontab: permission denied" >&2; return 1; fi ;;
    esac
}

FAILED=0
check() {
    if [ "$1" = "$2" ]; then
        echo "PASS $3"
    else
        echo "FAIL $3"
        echo "  expected: $(printf '%q' "$2")"
        echo "  got:      $(printf '%q' "$1")"
        FAILED=1
    fi
}

HB="*/5 * * * * /usr/local/bin/dns-manager-heartbeat.sh"
OTHER="0 3 * * * /usr/local/bin/backup.sh"

check "$(type -t main)" "function" "sourcing install.sh defines the functions without running main"

rm -f "$CRONTAB_FILE"
install_heartbeat_cron > "$T/out"
check "$(cat "$CRONTAB_FILE")" "$HB" "fresh host (no crontab yet): the heartbeat line is installed"

printf '%s\n' "$OTHER" \
    "*/5 * * * * /usr/local/bin/dns-manager-heartbeat.sh >/dev/null" \
    "*/10 * * * * /usr/local/bin/dns-manager-sync-zones.sh" > "$CRONTAB_FILE"
install_heartbeat_cron > "$T/out"
check "$(cat "$CRONTAB_FILE")" "$(printf '%s\n%s' "$OTHER" "$HB")" \
    "upgrade: other entries kept, old heartbeat and legacy zone-sync replaced"

install_heartbeat_cron > "$T/out"
check "$(cat "$CRONTAB_FILE")" "$(printf '%s\n%s' "$OTHER" "$HB")" "re-run: still exactly one heartbeat line"

rm -f "$CRONTAB_FILE"
CRONTAB_WRITABLE=0
install_heartbeat_cron > "$T/out" 2>&1
check "$?" "0" "unwritable crontab: the installer carries on"
check "$(grep -c "Could not add the heartbeat" "$T/out")" "1" "unwritable crontab: a warning tells the operator"

exit $FAILED
