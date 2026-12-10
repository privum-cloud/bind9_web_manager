#!/usr/bin/env bash
# End-to-end test of install.sh, the way a user runs it: as root on a minimal
# host with nothing but curl. Two systemd containers on one Docker network:
#
#   1. install.sh --master from this checkout, then API and DNS checks;
#   2. install.sh --slave with the token the master printed, then replication
#      checks (zones present at join, pushed zones, NOTIFY, heartbeat, delete);
#   3. install.sh --master again over the running install: secrets, password,
#      zones and the slave link must survive it.
#
# Usage: tests/e2e/run.sh [image]   (default debian:13; needs Docker on Linux,
#        because the checks reach the containers by their bridge addresses)
# Installer output is kept in $E2E_LOG_DIR (default: a new temporary directory).
set -euo pipefail

REPO="$(cd "$(dirname "$0")/../.." && pwd)"
IMAGE="${1:-debian:13}"
TAG="dns-manager-e2e:$(echo "$IMAGE" | tr ':/' '--')"
RUN="dme2e-$$"
NET="$RUN"
MASTER="$RUN-master"
SLAVE="$RUN-slave"
LOGS="${E2E_LOG_DIR:-$(mktemp -d)}"
mkdir -p "$LOGS"
STATE="$LOGS/state.json"
CHECK=(python3 "$REPO/tests/e2e/check.py" --state "$STATE" --master "$MASTER" --slave "$SLAVE")

# Installer warnings are failures unless listed here: a warning is how the
# missing heartbeat cron went unnoticed. Add an entry only for a condition
# that is expected in this test environment.
ALLOWED_WARNINGS=(
    'No firewall detected'
    'Restrict TCP 5001 on this host to the master'
)

step() { echo; echo "=== $*"; }

cleanup() {
    local status=$?
    if [ "$status" -ne 0 ]; then
        step "FAILED - diagnostics (installer logs in $LOGS)"
        for c in "$MASTER" "$SLAVE"; do
            docker exec "$c" journalctl --no-pager -n 60 \
                -u dns-manager-api -u named -u nginx -u slave-agent -u cron 2>/dev/null \
                | sed "s/^/[$c] /" || true
            # gunicorn writes Python errors to its own log, not to the journal.
            docker exec "$c" tail -n 40 /var/log/dns-manager/error.log 2>/dev/null \
                | sed "s/^/[$c error.log] /" || true
        done
    fi
    docker rm -f "$MASTER" "$SLAVE" >/dev/null 2>&1 || true
    docker network rm "$NET" >/dev/null 2>&1 || true
    exit "$status"
}
trap cleanup EXIT

start_host() {
    local name="$1"
    docker run -d --name "$name" --hostname "${name##*-}" --network "$NET" \
        --privileged --cgroupns=host -v /sys/fs/cgroup:/sys/fs/cgroup:rw \
        --tmpfs /run --tmpfs /run/lock -v "$REPO:/src:ro" "$TAG" >/dev/null
    local state=""
    for _ in $(seq 1 90); do
        state=$(docker exec "$name" systemctl is-system-running 2>/dev/null || true)
        case "$state" in running|degraded) break ;; esac
        sleep 1
    done
    case "$state" in running|degraded) ;; *) echo "systemd did not start in $name ($state)"; return 1 ;; esac
    # Docker's marker file switches the API's config to container defaults
    # (config.py IS_DOCKER), which a native install never sees. Test artefact.
    docker exec "$name" rm -f /.dockerenv
}

ip_of() {
    docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' "$1"
}

# Runs the installer in a container; the output goes to a log, the [OK],
# [WARN] and [ERROR] lines to the console. Fails on an unexpected warning.
install_in() {
    local name="$1" log="$2"
    shift 2
    if ! docker exec "$name" bash /src/install.sh "$@" --source-dir=/src > "$log" 2>&1; then
        sed 's/\x1b\[[0-9;]*m//g' "$log" | tail -n 60
        echo "install.sh $* failed in $name"
        return 1
    fi
    local lines unexpected
    lines=$(sed 's/\x1b\[[0-9;]*m//g' "$log" | grep -E '^\[(OK|WARN|ERROR)\]' || true)
    echo "$lines"
    unexpected=$(echo "$lines" | grep '^\[WARN\]' | grep -vF "${ALLOWED_WARNINGS[@]/#/-e}" || true)
    if [ -n "$unexpected" ]; then
        echo "Unexpected installer warnings:"
        echo "$unexpected"
        return 1
    fi
}

step "Image $IMAGE"
docker build -q -t "$TAG" --build-arg BASE="$IMAGE" "$REPO/tests/e2e" >/dev/null
docker network create "$NET" >/dev/null
start_host "$MASTER"
start_host "$SLAVE"
MASTER_IP=$(ip_of "$MASTER")
SLAVE_IP=$(ip_of "$SLAVE")
echo "master $MASTER_IP, slave $SLAVE_IP"

step "1. Master install"
install_in "$MASTER" "$LOGS/master-install.log" --master
"${CHECK[@]}" --master-ip "$MASTER_IP" master

step "2. Slave install"
TOKEN=$(docker exec "$MASTER" cat /opt/dns-manager/slave-token.txt)
install_in "$SLAVE" "$LOGS/slave-install.log" --slave --master-ip="$MASTER_IP" --token="$TOKEN"
"${CHECK[@]}" --master-ip "$MASTER_IP" --slave-ip "$SLAVE_IP" slave

step "3. Master installer run again over the live install"
"${CHECK[@]}" --master-ip "$MASTER_IP" fingerprint
install_in "$MASTER" "$LOGS/master-rerun.log" --master
"${CHECK[@]}" --master-ip "$MASTER_IP" --slave-ip "$SLAVE_IP" rerun

step "All end-to-end checks passed on $IMAGE"
