#!/bin/bash
#===============================================================================
# PRIVUM DNS Manager - Unified Installation Script
#
# Usage:
#   Master: curl -fsSL https://get.privum.cloud/dns | sudo bash -s -- --master
#   Slave:  curl -fsSL https://get.privum.cloud/dns | sudo bash -s -- --slave --master-ip=<IP> --token=<TOKEN>
#
# Project: https://github.com/privum-cloud/bind9_web_manager
# License: AGPL-3.0-or-later
# Version: 2.0.0
#===============================================================================

set -e

# Version and URLs
# Renamed from VERSION: detect_distro() sources /etc/os-release, which defines
# its own VERSION ("24.04.5 LTS (Noble Numbat)") and silently clobbered ours.
APP_VERSION="2.0.0"
REPO_URL="https://github.com/privum-cloud/bind9_web_manager.git"
RELEASE_URL="https://github.com/privum-cloud/bind9_web_manager/archive/refs/tags/v${APP_VERSION}.tar.gz"
RAW_URL="https://raw.githubusercontent.com/privum-cloud/bind9_web_manager/main"

# Colors
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
CYAN='\033[0;36m'
NC='\033[0m'

# Installation mode
MODE=""
MASTER_IP=""
MASTER_TOKEN=""
RESET_BIND_CONFIG=""
SOURCE_DIR=""

# Configuration
INSTALL_DIR="/opt/dns-manager"
DATA_DIR="${INSTALL_DIR}/data"
LOG_DIR="/var/log/dns-manager"
WEB_DIR="/var/www/dns-manager"
SERVICE_USER="dns-manager"
# Set by download_source(): a private mktemp directory. A fixed path under /tmp
# can be created in advance by any local user, who then owns the tree root
# builds, installs and runs code from.
TEMP_DIR=""

# BIND resolver behaviour. These servers answer authoritatively for their own
# zones and forward everything else, so internal clients can point at them as
# their only resolver. Recursion is NOT opened to the world on purpose: a public
# open resolver is a DNS amplification reflector. "localnets" covers the directly
# attached networks; use --allow-recursion to add a routed VPN subnet.
FORWARDERS="1.1.1.1; 1.0.0.1;"
ALLOW_RECURSION="localhost; localnets;"

#===============================================================================
# Helper Functions
#===============================================================================

print_banner() {
    echo -e "${CYAN}"
    echo "╔═══════════════════════════════════════════════════════════════╗"
    echo "║                                                               ║"
    echo "║     ██████╗ ██████╗ ██╗██╗   ██╗██╗   ██╗███╗   ███╗          ║"
    echo "║     ██╔══██╗██╔══██╗██║██║   ██║██║   ██║████╗ ████║          ║"
    echo "║     ██████╔╝██████╔╝██║██║   ██║██║   ██║██╔████╔██║          ║"
    echo "║     ██╔═══╝ ██╔══██╗██║╚██╗ ██╔╝██║   ██║██║╚██╔╝██║          ║"
    echo "║     ██║     ██║  ██║██║ ╚████╔╝ ╚██████╔╝██║ ╚═╝ ██║          ║"
    echo "║     ╚═╝     ╚═╝  ╚═╝╚═╝  ╚═══╝   ╚═════╝ ╚═╝     ╚═╝          ║"
    echo "║                                                               ║"
    echo "║                 DNS Manager v.2.0.0                           ║"
    echo "║                   https://privum.cloud                        ║"
    echo "║                                                               ║"
    echo "╚═══════════════════════════════════════════════════════════════╝"
    echo -e "${NC}"
}

log_info() {
    echo -e "${BLUE}[INFO]${NC} $1"
}

log_success() {
    echo -e "${GREEN}[OK]${NC} $1"
}

log_warn() {
    echo -e "${YELLOW}[WARN]${NC} $1"
}

log_error() {
    echo -e "${RED}[ERROR]${NC} $1"
}

show_usage() {
    echo "PRIVUM DNS Manager - Installation Script v${APP_VERSION}"
    echo ""
    echo "Usage:"
    echo "  Master server:"
    echo "    curl -fsSL https://get.privum.cloud/dns | sudo bash -s -- --master"
    echo ""
    echo "  Slave server:"
    echo "    curl -fsSL https://get.privum.cloud/dns | sudo bash -s -- --slave --master-ip=<IP> --token=<TOKEN>"
    echo ""
    echo "Options:"
    echo "  --master              Install as master server (API + Frontend + BIND9)"
    echo "  --slave               Install as slave server (BIND9 only)"
    echo "  --master-ip=<IP>      Master server IP (required for slave)"
    echo "  --token=<TOKEN>       Integration token from master (required for slave)"
    echo "  --forwarders=<LIST>   Upstream resolvers for public names"
    echo "                        (default: 1.1.1.1; 1.0.0.1 -- Cloudflare)"
    echo "  --allow-recursion=<LIST>"
    echo "                        Who may use this server as a resolver"
    echo "                        (default: localhost; localnets)"
    echo "  --source-dir=<PATH>   Install from a local copy of this repository"
    echo "                        instead of downloading it (offline installs,"
    echo "                        testing a branch)"
    echo "  --reset-bind-config   Rebuild named.conf.local from the template,"
    echo "                        DISCARDING the zones declared in it (a backup"
    echo "                        is kept). Without this, re-running the installer"
    echo "                        leaves existing zone declarations alone."
    echo "  --help, -h            Show this help message"
    echo ""
    echo "Examples:"
    echo "  sudo bash install.sh --master"
    echo "  sudo bash install.sh --slave --master-ip=192.0.2.10 --token=<TOKEN>"
    echo ""
    exit 0
}

check_root() {
    if [[ $EUID -ne 0 ]]; then
        log_error "This script must be run as root (use sudo)"
        exit 1
    fi
}

# Normalise a BIND address list so every entry ends with ';'. Accepts commas,
# semicolons or spaces, so --forwarders="9.9.9.9, 149.112.112.112" also works.
normalize_addr_list() {
    local out="" item
    for item in $(echo "$1" | tr ',;' '  '); do
        out="${out}${item}; "
    done
    echo "${out% }"
}

parse_arguments() {
    if [ $# -eq 0 ]; then
        show_usage
    fi

    for arg in "$@"; do
        case $arg in
            --master)
                MODE="master"
                ;;
            --slave)
                MODE="slave"
                ;;
            --master-ip=*)
                MASTER_IP="${arg#*=}"
                ;;
            --token=*)
                MASTER_TOKEN="${arg#*=}"
                ;;
            --forwarders=*)
                FORWARDERS="${arg#*=}"
                ;;
            --allow-recursion=*)
                ALLOW_RECURSION="${arg#*=}"
                ;;
            --reset-bind-config)
                RESET_BIND_CONFIG="yes"
                ;;
            --source-dir=*)
                SOURCE_DIR="${arg#*=}"
                ;;
            --help|-h)
                show_usage
                ;;
            *)
                log_error "Unknown argument: $arg"
                show_usage
                ;;
        esac
    done

    # Validate arguments
    if [ -z "$MODE" ]; then
        log_error "Please specify --master or --slave"
        show_usage
    fi

    if [ "$MODE" == "slave" ]; then
        if [ -z "$MASTER_IP" ]; then
            log_error "Master IP is required for slave installation (--master-ip=<IP>)"
            exit 1
        fi
        if [ -z "$MASTER_TOKEN" ]; then
            log_error "Integration token is required for slave installation (--token=<TOKEN>)"
            exit 1
        fi
    fi

    if [ -n "$SOURCE_DIR" ]; then
        # Absolute now: download_source changes into a temporary directory first.
        if ! SOURCE_DIR="$(cd "$SOURCE_DIR" 2>/dev/null && pwd)" \
            || [ ! -f "${SOURCE_DIR}/install.sh" ] || [ ! -d "${SOURCE_DIR}/web-manager" ]; then
            log_error "--source-dir must be a copy of this repository (install.sh and web-manager/)"
            exit 1
        fi
    fi

    FORWARDERS="$(normalize_addr_list "$FORWARDERS")"
    ALLOW_RECURSION="$(normalize_addr_list "$ALLOW_RECURSION")"
}

detect_distro() {
    if [ -f /etc/os-release ]; then
        . /etc/os-release
        DISTRO=$ID
        DISTRO_VERSION=$VERSION_ID
        DISTRO_FAMILY=""

        case $DISTRO in
            ubuntu|debian|linuxmint)
                DISTRO_FAMILY="debian"
                PKG_MANAGER="apt-get"
                PKG_UPDATE="apt-get update"
                PKG_INSTALL="apt-get install -y"
                BIND_SERVICE="named"
                BIND_USER="bind"
                BIND_GROUP="bind"
                BIND_CONFIG_DIR="/etc/bind"
                BIND_ZONES_DIR="/var/lib/bind/zones"
                NGINX_SITES_DIR="/etc/nginx/sites-enabled"
                ;;
            centos|rhel|rocky|almalinux|fedora)
                DISTRO_FAMILY="rhel"
                PKG_MANAGER="dnf"
                PKG_UPDATE="dnf check-update || true"
                PKG_INSTALL="dnf install -y"
                BIND_SERVICE="named"
                BIND_USER="named"
                BIND_GROUP="named"
                BIND_CONFIG_DIR="/etc/named"
                BIND_ZONES_DIR="/var/named/zones"
                NGINX_SITES_DIR="/etc/nginx/conf.d"

                if [[ "$DISTRO" == "centos" && "${DISTRO_VERSION%%.*}" -le 7 ]]; then
                    PKG_MANAGER="yum"
                    PKG_UPDATE="yum check-update || true"
                    PKG_INSTALL="yum install -y"
                fi
                ;;
            *)
                log_error "Unsupported distribution: $DISTRO"
                log_error "Supported: Ubuntu, Debian, CentOS, RHEL, Rocky, AlmaLinux"
                exit 1
                ;;
        esac

        log_info "Detected: $DISTRO $DISTRO_VERSION ($DISTRO_FAMILY family)"
    else
        log_error "Cannot detect distribution"
        exit 1
    fi
}

# The pinned dependencies need Python 3.10 or newer. Without this check an
# older system fails deep inside pip with "No matching distribution".
require_python() {
    local version
    version=$(python3 -c 'import sys; print("%d.%d" % sys.version_info[:2])' 2>/dev/null || echo "none")
    if ! python3 -c 'import sys; sys.exit(sys.version_info < (3, 10))' 2>/dev/null; then
        log_error "Python 3.10 or newer is required; this system has: ${version}."
        log_error "Debian 12 and 13 and Ubuntu 22.04 and 24.04 provide it."
        exit 1
    fi
}

generate_secret_key() {
    python3 -c "import secrets; print(secrets.token_hex(32))"
}

# Run a command as the service user with a clean environment, as `sudo -u`
# did, but without needing sudo: minimal Debian/Ubuntu systems and containers
# installed as root often lack it, while runuser ships with util-linux.
# Leading NAME=value arguments are passed to env and set for the command.
as_service_user() {
    runuser -u "${SERVICE_USER}" -- env -i PATH=/usr/local/bin:/usr/bin:/bin \
        LANG=C.UTF-8 HOME="${INSTALL_DIR}" "$@"
}

generate_admin_password() {
    python3 -c "import secrets; import string; chars = string.ascii_letters + string.digits; print(''.join(secrets.choice(chars) for _ in range(16)))"
}

#===============================================================================
# Master Installation Functions
#===============================================================================

download_source() {
    log_info "Downloading PRIVUM DNS Manager v${APP_VERSION}..."

    TEMP_DIR=$(mktemp -d /tmp/dns-manager-install.XXXXXXXXXX)
    trap 'rm -rf "$TEMP_DIR"' EXIT
    cd "$TEMP_DIR"

    if [ -n "$SOURCE_DIR" ]; then
        # Build artefacts and git metadata are left behind: the installer
        # creates its own virtualenv and runs npm ci.
        tar -C "$SOURCE_DIR" --exclude=.git --exclude=node_modules --exclude=venv \
            --exclude=__pycache__ -cf - . | tar -xf -
        log_success "Using the local source in ${SOURCE_DIR}"
        return 0
    fi

    # Try to download release tarball
    if curl -fsSL "$RELEASE_URL" -o dns-manager.tar.gz 2>/dev/null; then
        tar -xzf dns-manager.tar.gz --strip-components=1
        rm -f dns-manager.tar.gz
        log_success "Downloaded release v${APP_VERSION}"
    else
        # Fallback: clone from git
        log_info "Downloading from git repository..."
        if command -v git &> /dev/null; then
            git clone --depth 1 "$REPO_URL" .
            log_success "Cloned repository"
        else
            log_error "Could not download source. Please install git."
            exit 1
        fi
    fi
}

# Major version of the `node` on PATH (18 for v18.19.1), or 0 when there is
# none or its version cannot be read.
node_major() {
    local version
    version=$(node -v 2>/dev/null) || version=""
    version=${version#v}
    version=${version%%.*}
    if [[ "$version" =~ ^[0-9]+$ ]]; then
        echo "$version"
    else
        echo 0
    fi
}

install_dependencies_master() {
    log_info "Installing dependencies..."

    $PKG_UPDATE

    if [ "$DISTRO_FAMILY" == "debian" ]; then
        $PKG_INSTALL \
            bind9 \
            bind9-utils \
            bind9-dnsutils \
            python3 \
            python3-pip \
            python3-venv \
            nginx \
            curl \
            git \
            build-essential \
            libffi-dev \
            libssl-dev
    else
        $PKG_INSTALL epel-release || true
        $PKG_INSTALL \
            bind \
            bind-utils \
            python3 \
            python3-pip \
            python3-devel \
            nginx \
            curl \
            git \
            gcc \
            libffi-devel \
            openssl-devel
    fi

    # Install Node.js 20 LTS, or upgrade an older one: the frontend build
    # (React Router 7) needs Node >= 20.
    if [ "$(node_major)" -lt 20 ]; then
        if command -v node &> /dev/null; then
            log_info "Upgrading Node.js $(node -v 2>/dev/null) to Node.js 20..."
        else
            log_info "Installing Node.js 20..."
        fi
        if [ "$DISTRO_FAMILY" == "debian" ]; then
            curl -fsSL https://deb.nodesource.com/setup_20.x | bash -
        else
            curl -fsSL https://rpm.nodesource.com/setup_20.x | bash -
        fi
        $PKG_INSTALL nodejs
        hash -r
        if [ "$(node_major)" -lt 20 ]; then
            log_error "Node.js >= 20 is required, but $(command -v node || echo node) is $(node -v 2>/dev/null || echo missing)."
            log_error "Remove or upgrade that Node.js (an older install earlier on PATH, or a dnf module stream) and re-run the installer."
            exit 1
        fi
    fi

    log_success "Dependencies installed"
}

configure_bind_master() {
    log_info "Configuring BIND9 as master..."

    mkdir -p "$BIND_ZONES_DIR"
    mkdir -p /var/log/named

    chown -R ${BIND_USER}:${BIND_GROUP} "$BIND_ZONES_DIR"
    chown -R ${BIND_USER}:${BIND_GROUP} /var/log/named

    # Generate RNDC key
    RNDC_KEY_PATH="${BIND_CONFIG_DIR}/rndc.key"
    if [ ! -f "$RNDC_KEY_PATH" ]; then
        log_info "Generating RNDC key..."
        rndc-confgen -a -k rndc-key -c "$RNDC_KEY_PATH"
        chown root:${BIND_GROUP} "$RNDC_KEY_PATH"
        chmod 640 "$RNDC_KEY_PATH"
    fi

    cp "$RNDC_KEY_PATH" /etc/rndc.key
    chown root:${BIND_GROUP} /etc/rndc.key
    chmod 640 /etc/rndc.key

    # Copy configuration files
    if [ "$DISTRO_FAMILY" == "rhel" ]; then
        sed -e "s|{{ALLOW_RECURSION}}|${ALLOW_RECURSION}|g" \
            -e "s|{{FORWARDERS}}|${FORWARDERS}|g" \
            -e "s|/var/cache/bind|/var/named|g" \
            "${TEMP_DIR}/configs/bind/named.conf.options.master" > "${BIND_CONFIG_DIR}/named.conf.options"
    else
        sed -e "s|{{ALLOW_RECURSION}}|${ALLOW_RECURSION}|g" \
            -e "s|{{FORWARDERS}}|${FORWARDERS}|g" \
            "${TEMP_DIR}/configs/bind/named.conf.options.master" > "${BIND_CONFIG_DIR}/named.conf.options"
    fi

    # named.conf.local carries the zone declarations the API writes at runtime, so
    # it is state rather than installer output. Rendering the template over it --
    # which is what re-running the installer used to do -- left every zone file on
    # disk but dropped the zones from BIND and from the API, which enumerates them
    # out of this file. So keep it when it is already ours; --reset-bind-config
    # forces a rebuild and keeps a timestamped backup.
    #
    # The test is whether the file carries our header, not merely whether it
    # exists: the bind9 package ships its own commented named.conf.local, which a
    # first install has to replace or there would be no controls block, no rndc
    # key include and no "slaves" ACL.
    #
    # named.conf.options above is deliberately regenerated: that one really is
    # installer output, and an upgrade is how a host picks up new settings there.
    NAMED_CONF_LOCAL="${BIND_CONFIG_DIR}/named.conf.local"
    if grep -q "managed by DNS Manager" "$NAMED_CONF_LOCAL" 2>/dev/null \
       && [ "$RESET_BIND_CONFIG" != "yes" ]; then
        EXISTING_ZONES=$(grep -cE '^[[:space:]]*zone[[:space:]]+"' "$NAMED_CONF_LOCAL" || true)
        log_info "Keeping existing $NAMED_CONF_LOCAL (${EXISTING_ZONES} zone(s) declared)"
        log_info "Pass --reset-bind-config to rebuild it from the template instead"
    else
        if [ -s "$NAMED_CONF_LOCAL" ]; then
            NAMED_CONF_LOCAL_BACKUP="${NAMED_CONF_LOCAL}.bak-$(date +%Y%m%d-%H%M%S)"
            cp -a "$NAMED_CONF_LOCAL" "$NAMED_CONF_LOCAL_BACKUP"
            # A warning only when zones are dropped: on a first install this is
            # the package's commented default, and warning there every time
            # teaches people to skip the installer's warnings.
            REPLACED_ZONES=$(grep -cE '^[[:space:]]*zone[[:space:]]+"' "$NAMED_CONF_LOCAL_BACKUP" || true)
            if [ "${REPLACED_ZONES:-0}" -gt 0 ]; then
                log_warn "Replacing $NAMED_CONF_LOCAL, which declared ${REPLACED_ZONES} zone(s); previous version kept at $NAMED_CONF_LOCAL_BACKUP"
            else
                log_info "Replacing the default $NAMED_CONF_LOCAL (no zones declared); previous version kept at $NAMED_CONF_LOCAL_BACKUP"
            fi
        fi
        sed "s|{{RNDC_KEY_PATH}}|${RNDC_KEY_PATH}|g" \
            "${TEMP_DIR}/configs/bind/named.conf.local.master.template" > "$NAMED_CONF_LOCAL"
    fi

    chown root:${BIND_GROUP} "${BIND_CONFIG_DIR}/named.conf.options"
    chmod 644 "${BIND_CONFIG_DIR}/named.conf.options"

    # For RHEL, rewrite main named.conf
    if [ "$DISTRO_FAMILY" == "rhel" ]; then
        NAMED_CONF="/etc/named.conf"
        cp "$NAMED_CONF" "${NAMED_CONF}.original" 2>/dev/null || true

        cat > "$NAMED_CONF" << 'NAMEDCONF'
// named.conf - DNS Manager Configuration
include "/etc/named/named.conf.options";
include "/etc/named/named.conf.local";
zone "." IN { type hint; file "named.ca"; };
include "/etc/named.rfc1912.zones";
include "/etc/named.root.key";
NAMEDCONF

        chown root:${BIND_GROUP} "$NAMED_CONF"
        chmod 644 "$NAMED_CONF"
    fi

    chown root:${BIND_GROUP} "$NAMED_CONF_LOCAL"
    chmod 664 "$NAMED_CONF_LOCAL"

    log_info "Validating BIND configuration..."
    named-checkconf || {
        log_error "BIND configuration validation failed"
        exit 1
    }

    systemctl enable $BIND_SERVICE
    systemctl restart $BIND_SERVICE

    sleep 2
    if systemctl is-active --quiet $BIND_SERVICE; then
        log_success "BIND9 master configured and running"
    else
        log_error "BIND9 failed to start"
        journalctl -u $BIND_SERVICE --no-pager -n 20
        exit 1
    fi
}

install_api() {
    log_info "Installing DNS Manager API..."

    if ! id "$SERVICE_USER" &>/dev/null; then
        useradd -r -s /bin/false -d "$INSTALL_DIR" "$SERVICE_USER"
    fi

    mkdir -p "$INSTALL_DIR"
    mkdir -p "$DATA_DIR"
    mkdir -p "$LOG_DIR"

    cp -r "${TEMP_DIR}/web-manager/"* "$INSTALL_DIR/"

    # Shared secret used for master <-> slave-agent push. Generated once on
    # master install, served to slaves via /api/slaves/config so all nodes
    # share the same token. Re-using avoids the file getting rewritten on
    # upgrade.
    if [ ! -f "${INSTALL_DIR}/slave-agent.token" ]; then
        openssl rand -hex 32 > "${INSTALL_DIR}/slave-agent.token"
        chown root:${SERVICE_USER} "${INSTALL_DIR}/slave-agent.token"
        chmod 640 "${INSTALL_DIR}/slave-agent.token"
        log_success "Generated slave-agent shared token"
    fi

    log_info "Creating Python virtual environment..."
    python3 -m venv "${INSTALL_DIR}/venv"

    log_info "Installing Python dependencies..."
    "${INSTALL_DIR}/venv/bin/pip" install --upgrade pip
    "${INSTALL_DIR}/venv/bin/pip" install -r "${INSTALL_DIR}/requirements.txt"

    # Keep the signing key across re-runs (a new one logs everybody out), but
    # replace one that is missing or too short to be safe.
    SECRET_KEY=""
    if [ -f "${INSTALL_DIR}/.env" ]; then
        SECRET_KEY=$(grep -E '^FLASK_SECRET_KEY=' "${INSTALL_DIR}/.env" | head -n1 | cut -d= -f2-)
    fi
    if [ "${#SECRET_KEY}" -lt 32 ]; then
        SECRET_KEY=$(generate_secret_key)
    fi

    # The 2FA encryption key is kept even more carefully: a new one would make
    # every enrolled user's 2FA secret unreadable. It is generated only when
    # there is none; a short one is kept as is (the API then refuses to start
    # and says why) rather than silently replaced.
    MFA_KEY=""
    MFA_OLD_KEYS=""
    if [ -f "${INSTALL_DIR}/.env" ]; then
        MFA_KEY=$(grep -E '^MFA_ENCRYPTION_KEY=' "${INSTALL_DIR}/.env" | head -n1 | cut -d= -f2-)
        MFA_OLD_KEYS=$(grep -E '^MFA_ENCRYPTION_OLD_KEYS=' "${INSTALL_DIR}/.env" | head -n1 | cut -d= -f2-)
    fi
    if [ -z "$MFA_KEY" ]; then
        MFA_KEY=$(generate_secret_key)
        log_info "Generated the 2FA encryption key (MFA_ENCRYPTION_KEY in ${INSTALL_DIR}/.env): back it up"
    fi

    # Without this the API falls back to detecting its own address, and an older
    # fallback of 127.0.0.1 is what put a loopback nameserver A record into every
    # zone created through the UI.
    SERVER_IP="${SERVER_IP:-$(hostname -I | awk '{print $1}')}"

    # Created empty with its final mode first, so the key is never readable.
    install -m 600 /dev/null "${INSTALL_DIR}/.env"
    cat > "${INSTALL_DIR}/.env" << EOF
FLASK_ENV=production
FLASK_SECRET_KEY=${SECRET_KEY}
MFA_ENCRYPTION_KEY=${MFA_KEY}
DNS_MASTER_HOST=localhost
DNS_MASTER_IP=${SERVER_IP}
ZONES_PATH=${BIND_ZONES_DIR}
RNDC_KEY_PATH=${BIND_CONFIG_DIR}/rndc.key
NAMED_CONF_LOCAL=${BIND_CONFIG_DIR}/named.conf.local
BIND_CONFIG_DIR=${BIND_CONFIG_DIR}
BACKUP_PATH=${INSTALL_DIR}/backups
EOF
    if [ -n "$MFA_OLD_KEYS" ]; then
        echo "MFA_ENCRYPTION_OLD_KEYS=${MFA_OLD_KEYS}" >> "${INSTALL_DIR}/.env"
    fi

    mkdir -p "${INSTALL_DIR}/backups"

    chown -R ${SERVICE_USER}:${SERVICE_USER} "$INSTALL_DIR"
    chown -R ${SERVICE_USER}:${SERVICE_USER} "$DATA_DIR"
    chown -R ${SERVICE_USER}:${SERVICE_USER} "$LOG_DIR"
    chmod 600 "${INSTALL_DIR}/.env"

    # The database holds password hashes, TOTP secrets and enrollment tokens;
    # the access log holds client addresses. Neither is for other local users.
    chmod 750 "$DATA_DIR" "$LOG_DIR" "${INSTALL_DIR}/backups"
    find "$DATA_DIR" -maxdepth 1 -type f -exec chmod 600 {} +

    # The recursive chown above also took these; they are root's.
    for secret_file in slave-agent.token admin-password.txt slave-token.txt; do
        if [ -f "${INSTALL_DIR}/${secret_file}" ]; then
            if [ "$secret_file" == "slave-agent.token" ]; then
                chown root:${SERVICE_USER} "${INSTALL_DIR}/${secret_file}"
                chmod 640 "${INSTALL_DIR}/${secret_file}"
            else
                chown root:root "${INSTALL_DIR}/${secret_file}"
                chmod 600 "${INSTALL_DIR}/${secret_file}"
            fi
        fi
    done

    usermod -aG ${BIND_GROUP} ${SERVICE_USER}
    chmod 775 "$BIND_ZONES_DIR"
    chmod g+s "$BIND_ZONES_DIR"

    NAMED_CONF_LOCAL="${BIND_CONFIG_DIR}/named.conf.local"
    chown ${SERVICE_USER}:${BIND_GROUP} "$NAMED_CONF_LOCAL"
    chmod 664 "$NAMED_CONF_LOCAL"

    log_info "Installing systemd service..."
    # The unit carries no secrets: it reads them from the 0600 .env.
    install -m 644 "${TEMP_DIR}/configs/systemd/dns-manager-api.service" \
        /etc/systemd/system/dns-manager-api.service

    if [ "$DISTRO_FAMILY" == "rhel" ]; then
        sed -i "s|/var/lib/bind/zones|${BIND_ZONES_DIR}|g" /etc/systemd/system/dns-manager-api.service
        sed -i "s|/etc/bind|${BIND_CONFIG_DIR}|g" /etc/systemd/system/dns-manager-api.service
    fi

    systemctl daemon-reload
    systemctl enable dns-manager-api
    # restart, not start: on a re-run the new code and unit must be picked up.
    systemctl restart dns-manager-api

    sleep 3
    if systemctl is-active --quiet dns-manager-api; then
        log_success "DNS Manager API installed and running"
    else
        log_error "DNS Manager API failed to start"
        journalctl -u dns-manager-api --no-pager -n 20
        exit 1
    fi
}

create_admin_user() {
    log_info "Creating admin user..."

    ADMIN_PASSWORD=$(generate_admin_password)

    cd "${INSTALL_DIR}"
    # Run as dns-manager user to ensure database is created with correct ownership.
    # The password is handed over in a 0600 file owned by the service user:
    # on a command line (sudo ... env VAR=value) it would be readable by every
    # local user in /proc while Python runs. A re-run never resets the
    # password of an admin that is already in use: only an account nobody has
    # logged in to yet (the one the API seeds on first start) is given a new one.
    # Write it BEFORE the chown: with fs.protected_regular (the default on Ubuntu
    # and Debian) the kernel refuses even root an O_CREAT open of a file in /tmp
    # that root does not own, so writing after the chown failed every install.
    ADMIN_PASSWORD_FILE=$(mktemp)
    chmod 600 "$ADMIN_PASSWORD_FILE"
    printf '%s' "${ADMIN_PASSWORD}" > "$ADMIN_PASSWORD_FILE"
    chown "${SERVICE_USER}" "$ADMIN_PASSWORD_FILE"
    ADMIN_RESULT=$(as_service_user ADMIN_PASSWORD_FILE="${ADMIN_PASSWORD_FILE}" \
        "${INSTALL_DIR}/venv/bin/python" << EOF
import os
import sys
sys.path.insert(0, '${INSTALL_DIR}')
from app import app
from models import db, User

with open(os.environ['ADMIN_PASSWORD_FILE']) as handle:
    password = handle.read()

with app.app_context():
    existing = User.query.filter_by(username='admin').first()
    if existing and existing.last_login is not None:
        print('kept')
    else:
        if existing:
            admin = existing
        else:
            admin = User(
                username='admin',
                email='admin@localhost',
                role='admin',
                active=True
            )
            db.session.add(admin)
        admin.set_password(password)
        # Break-glass account: keeps password login when SSO is enabled.
        admin.is_local_admin = True
        admin.must_change_password = True
        db.session.commit()
        print('set')
EOF
)

    rm -f "$ADMIN_PASSWORD_FILE"

    if [ "$(echo "$ADMIN_RESULT" | tail -n1)" == "set" ]; then
        ADMIN_PASSWORD_SET="yes"
        install -m 600 -o root -g root /dev/null "${INSTALL_DIR}/admin-password.txt"
        echo "${ADMIN_PASSWORD}" > "${INSTALL_DIR}/admin-password.txt"
        log_success "Admin user created"
    else
        log_info "Existing admin account kept (password unchanged)"
    fi
}

build_frontend() {
    log_info "Building frontend..."

    cd "${TEMP_DIR}/frontend"

    log_info "Installing npm dependencies..."
    # ci: exactly what package-lock.json pins, nothing resolved at install time.
    npm ci

    log_info "Building production bundle..."
    npm run build

    mkdir -p "$WEB_DIR"
    cp -r dist/* "$WEB_DIR/"

    chown -R root:root "$WEB_DIR"
    chmod -R 755 "$WEB_DIR"

    log_success "Frontend built and installed"
}

configure_nginx() {
    log_info "Configuring Nginx..."

    if [ "$DISTRO_FAMILY" == "debian" ]; then
        cp "${TEMP_DIR}/configs/nginx/dns-manager.conf" /etc/nginx/sites-available/dns-manager
        ln -sf /etc/nginx/sites-available/dns-manager /etc/nginx/sites-enabled/
        rm -f /etc/nginx/sites-enabled/default
    else
        cp "${TEMP_DIR}/configs/nginx/dns-manager.conf" /etc/nginx/conf.d/dns-manager.conf

        cat > /etc/nginx/nginx.conf << 'NGINXCONF'
user nginx;
worker_processes auto;
error_log /var/log/nginx/error.log;
pid /run/nginx.pid;
include /usr/share/nginx/modules/*.conf;
events { worker_connections 1024; }
http {
    log_format main '$remote_addr - $remote_user [$time_local] "$request" '
                    '$status $body_bytes_sent "$http_referer" '
                    '"$http_user_agent"';
    access_log /var/log/nginx/access.log main;
    sendfile on;
    tcp_nopush on;
    tcp_nodelay on;
    keepalive_timeout 65;
    types_hash_max_size 4096;
    include /etc/nginx/mime.types;
    default_type application/octet-stream;
    include /etc/nginx/conf.d/*.conf;
}
NGINXCONF
    fi

    if command -v getenforce &> /dev/null && [ "$(getenforce)" != "Disabled" ]; then
        log_info "Configuring SELinux..."
        chcon -R -t httpd_sys_content_t "$WEB_DIR" 2>/dev/null || true
        setsebool -P httpd_can_network_connect 1 2>/dev/null || true
    fi

    nginx -t || {
        log_error "Nginx configuration test failed"
        exit 1
    }

    systemctl enable nginx
    systemctl restart nginx

    log_success "Nginx configured"
}

configure_firewall() {
    log_info "Configuring firewall..."

    # SSH first: these rules are added whether or not the firewall is on, and
    # whoever enables it later must not lock themselves out of the server.
    local ssh_port
    ssh_port=$(sshd -T 2>/dev/null | awk '$1 == "port" {print $2; exit}')
    ssh_port=${ssh_port:-22}

    if command -v ufw &> /dev/null; then
        ufw allow "${ssh_port}/tcp" comment "SSH" 2>/dev/null || true
        ufw allow 53/tcp comment "DNS TCP" 2>/dev/null || true
        ufw allow 53/udp comment "DNS UDP" 2>/dev/null || true
        if [ "$MODE" == "master" ]; then
            ufw allow 80/tcp comment "HTTP" 2>/dev/null || true
            ufw allow 443/tcp comment "HTTPS" 2>/dev/null || true
        else
            # Nothing serves HTTP on a slave. The agent port is for the master
            # only: it edits BIND's configuration.
            ufw allow from "${MASTER_IP}" to any port 5001 proto tcp \
                comment "DNS Manager slave-agent (master only)" 2>/dev/null || true
        fi
        log_success "UFW rules added"
        if ! ufw status 2>/dev/null | grep -q "^Status: active"; then
            log_warn "UFW is installed but inactive: the rules above take effect after 'ufw enable'."
        fi
    elif command -v firewall-cmd &> /dev/null; then
        firewall-cmd --permanent --add-port="${ssh_port}/tcp" 2>/dev/null || true
        firewall-cmd --permanent --add-service=dns 2>/dev/null || true
        if [ "$MODE" == "master" ]; then
            firewall-cmd --permanent --add-service=http 2>/dev/null || true
            firewall-cmd --permanent --add-service=https 2>/dev/null || true
        else
            firewall-cmd --permanent --add-rich-rule="rule family=ipv4 source address=${MASTER_IP} port port=5001 protocol=tcp accept" 2>/dev/null || true
        fi
        firewall-cmd --reload 2>/dev/null || true
        log_success "firewalld rules added"
    else
        log_warn "No firewall detected"
        if [ "$MODE" != "master" ]; then
            log_warn "Restrict TCP 5001 on this host to the master (${MASTER_IP})."
        fi
    fi
}

cleanup_temp() {
    log_info "Cleaning up temporary files..."
    cd /
    if [ -n "$TEMP_DIR" ] && [ -d "$TEMP_DIR" ]; then
        rm -rf "$TEMP_DIR"
    fi
}

generate_slave_token() {
    # Generate a slave token via Python and save it
    log_info "Generating slave installation token..."

    cd "${INSTALL_DIR}"
    # Run as dns-manager user to ensure correct database permissions
    SLAVE_TOKEN=$(as_service_user "${INSTALL_DIR}/venv/bin/python" << 'EOF'
import sys
sys.path.insert(0, '/opt/dns-manager')
from app import app
from models import db, SlaveToken
from datetime import datetime, timedelta

with app.app_context():
    # Generate token using the model's method
    slave_token = SlaveToken.generate(user_id=None, expiry_minutes=1440)  # 24 hours
    # Only the hash is stored; this is the one time the value is available.
    print(slave_token.plaintext)
EOF
)

    if [ -n "$SLAVE_TOKEN" ]; then
        echo "${SLAVE_TOKEN}" > "${INSTALL_DIR}/slave-token.txt"
        chmod 600 "${INSTALL_DIR}/slave-token.txt"
        chown root:root "${INSTALL_DIR}/slave-token.txt"
        log_success "Slave token generated"
    else
        log_warn "Could not generate a slave token; create one with the API call shown at the end"
        SLAVE_TOKEN="<TOKEN>"
    fi
}

print_master_summary() {
    SERVER_IP=$(hostname -I | awk '{print $1}')
    if [ "${ADMIN_PASSWORD_SET:-no}" == "yes" ]; then
        ADMIN_PASS=$(cat "${INSTALL_DIR}/admin-password.txt" 2>/dev/null || echo "See ${INSTALL_DIR}/admin-password.txt")
    else
        ADMIN_PASS="(unchanged: the existing admin account was kept)"
    fi
    # There is no token screen in the web interface: tokens come from this
    # installer or from POST /api/slaves/tokens.
    SLAVE_TOKEN=$(cat "${INSTALL_DIR}/slave-token.txt" 2>/dev/null || echo "<TOKEN>")

    echo ""
    echo -e "${GREEN}═══════════════════════════════════════════════════════════════${NC}"
    echo -e "${GREEN}        PRIVUM DNS Manager - Installation Complete!            ${NC}"
    echo -e "${GREEN}═══════════════════════════════════════════════════════════════${NC}"
    echo ""
    echo -e "${CYAN}Access Information:${NC}"
    echo "  Web Interface: http://${SERVER_IP}"
    echo "  API Endpoint:  http://${SERVER_IP}/api"
    echo ""
    echo -e "${CYAN}Admin Credentials:${NC}"
    echo "  Username: admin"
    echo "  Password: ${ADMIN_PASS}"
    echo ""
    if [ "${ADMIN_PASSWORD_SET:-no}" == "yes" ]; then
        echo -e "${YELLOW}  ⚠ You will be asked to change it at first login.${NC}"
        echo -e "${YELLOW}  ⚠ Delete ${INSTALL_DIR}/admin-password.txt after noting the password!${NC}"
    fi
    echo ""
    echo -e "${YELLOW}  ⚠ This install serves plain HTTP: passwords and session tokens cross${NC}"
    echo -e "${YELLOW}    the network unencrypted. Before exposing it beyond a trusted LAN,${NC}"
    echo -e "${YELLOW}    enable the HTTPS server block in the nginx site config.${NC}"
    echo ""
    echo -e "${CYAN}══════════════════════════════════════════════════════════════=${NC}"
    echo -e "${CYAN}  SLAVE INSTALLATION COMMAND (copy & run on slave server):${NC}"
    echo -e "${CYAN}══════════════════════════════════════════════════════════════=${NC}"
    echo ""
    echo -e "  ${GREEN}curl -fsSL https://get.privum.cloud/dns | sudo bash -s -- --slave \\\\${NC}"
    echo -e "  ${GREEN}    --master-ip=${SERVER_IP} \\\\${NC}"
    echo -e "  ${GREEN}    --token=${SLAVE_TOKEN}${NC}"
    echo ""
    if [ -f "${INSTALL_DIR}/slave-token.txt" ]; then
        echo -e "${YELLOW}  ⚠ Token saved to: ${INSTALL_DIR}/slave-token.txt${NC}"
    fi
    echo -e "${YELLOW}  ⚠ A token joins one slave and expires after 24 hours.${NC}"
    echo -e "${YELLOW}  ⚠ Create one per extra slave: curl -X POST http://<this-host>/api/slaves/tokens \\\\${NC}"
    echo -e "${YELLOW}      -H \"Authorization: Bearer <admin-jwt>\"${NC}"
    echo ""
    echo -e "${CYAN}Service Management:${NC}"
    echo "  systemctl {start|stop|restart|status} dns-manager-api"
    echo "  systemctl {start|stop|restart|status} ${BIND_SERVICE}"
    echo "  systemctl {start|stop|restart|status} nginx"
    echo ""
    echo -e "${GREEN}═══════════════════════════════════════════════════════════════${NC}"
}

#===============================================================================
# Slave Installation Functions
#===============================================================================

install_dependencies_slave() {
    log_info "Installing dependencies..."

    $PKG_UPDATE

    # python3 (with venv) runs the slave agent, and cron runs the heartbeat.
    # Minimal systems ship without them: the agent step then failed with
    # "python3: command not found", and the heartbeat was never scheduled.
    # cron without its recommends, which pull in a mail server on Debian.
    if [ "$DISTRO_FAMILY" == "debian" ]; then
        $PKG_INSTALL bind9 bind9-utils bind9-dnsutils curl jq python3 python3-venv
        $PKG_INSTALL --no-install-recommends cron
        systemctl enable --now cron >/dev/null 2>&1 || true
    else
        $PKG_INSTALL bind bind-utils curl jq python3 cronie
        systemctl enable --now crond >/dev/null 2>&1 || true
    fi

    log_success "Dependencies installed"
}

fetch_master_config() {
    log_info "Fetching configuration from master server..."

    MASTER_URL="http://${MASTER_IP}"

    if ! curl -s --connect-timeout 5 "${MASTER_URL}/health" > /dev/null; then
        log_error "Cannot connect to master server at ${MASTER_URL}"
        exit 1
    fi

    log_info "Validating integration token..."
    # The token travels in a header: a query string ends up in the master's
    # access logs. Masters older than this installer only read the query
    # string, hence the fallback.
    CONFIG_RESPONSE=$(curl -s -X POST "${MASTER_URL}/api/slaves/config" \
        -H "X-Slave-Token: ${MASTER_TOKEN}")

    if ! echo "$CONFIG_RESPONSE" | jq -e '.zones' > /dev/null 2>&1; then
        CONFIG_RESPONSE=$(curl -s -G "${MASTER_URL}/api/slaves/config" \
            --data-urlencode "token=${MASTER_TOKEN}")
    fi

    if ! echo "$CONFIG_RESPONSE" | jq -e '.zones' > /dev/null 2>&1; then
        ERROR_MSG=$(echo "$CONFIG_RESPONSE" | jq -r '.error // "unexpected response"' 2>/dev/null)
        log_error "Failed to get configuration: ${ERROR_MSG:-no response}"
        exit 1
    fi

    ZONES_JSON=$(echo "$CONFIG_RESPONSE" | jq -c '.zones')
    SLAVE_AGENT_TOKEN=$(echo "$CONFIG_RESPONSE" | jq -r '.slave_agent_token // empty')

    if [ -z "$SLAVE_AGENT_TOKEN" ]; then
        log_warn "Master did not return slave-agent token — slave-agent will be disabled."
        log_warn "Re-run on the master: 'openssl rand -hex 32 > /opt/dns-manager/slave-agent.token' and restart the API."
    fi

    log_success "Configuration received from master"
}

configure_bind_slave() {
    log_info "Configuring BIND9 as slave..."

    mkdir -p "$BIND_ZONES_DIR"
    mkdir -p /var/log/named

    chown -R ${BIND_USER}:${BIND_GROUP} "$BIND_ZONES_DIR"
    chown -R ${BIND_USER}:${BIND_GROUP} /var/log/named

    # The slave has its own RNDC key. rndc only ever talks to the local named
    # over loopback, so there is nothing to share with the master -- and a
    # shared key would let any slave control the master's named.
    RNDC_KEY_PATH="${BIND_CONFIG_DIR}/rndc.key"
    rm -f "$RNDC_KEY_PATH"
    rndc-confgen -a -k rndc-key -c "$RNDC_KEY_PATH" > /dev/null
    chown root:${BIND_GROUP} "$RNDC_KEY_PATH"
    chmod 640 "$RNDC_KEY_PATH"

    cp "$RNDC_KEY_PATH" /etc/rndc.key
    chown root:${BIND_GROUP} /etc/rndc.key
    chmod 640 /etc/rndc.key

    if [ "$DISTRO_FAMILY" == "rhel" ]; then
        BIND_CACHE_DIR="/var/named"
    else
        BIND_CACHE_DIR="/var/cache/bind"
    fi

    cat > "${BIND_CONFIG_DIR}/named.conf.options" << EOF
options {
    directory "${BIND_CACHE_DIR}";
    recursion yes;
    allow-recursion { ${ALLOW_RECURSION} };
    forwarders { ${FORWARDERS} };
    forward only;
    allow-query { any; };
    allow-transfer { none; };
    notify no;
    dnssec-validation auto;
    listen-on { any; };
    listen-on-v6 { any; };
    querylog yes;
    version "PRIVUM DNS Manager Slave";
};
logging {
    channel default_log {
        file "/var/log/named/named.log" versions 3 size 5m;
        severity info;
        print-time yes;
        print-severity yes;
    };
    channel transfer_log {
        file "/var/log/named/transfer.log" versions 3 size 5m;
        severity info;
        print-time yes;
    };
    category default { default_log; };
    category xfer-in { transfer_log; };
    category xfer-out { transfer_log; };
    category notify { transfer_log; };
};
EOF

    NAMED_CONF_LOCAL="${BIND_CONFIG_DIR}/named.conf.local"

    cat > "$NAMED_CONF_LOCAL" << EOF
controls {
    inet 127.0.0.1 port 953 allow { 127.0.0.1; } keys { "rndc-key"; };
};
include "${RNDC_KEY_PATH}";
acl "masters" { ${MASTER_IP}; };
EOF

    ZONE_COUNT=$(echo "$ZONES_JSON" | jq 'length')
    log_info "Configuring $ZONE_COUNT zones..."

    for i in $(seq 0 $((ZONE_COUNT - 1))); do
        ZONE_NAME=$(echo "$ZONES_JSON" | jq -r ".[$i].name")
        ZONE_FILE=$(echo "$ZONES_JSON" | jq -r ".[$i].file")

        # Both values go straight into named.conf.local.
        if ! [[ "$ZONE_NAME" =~ ^[A-Za-z0-9_]([A-Za-z0-9_.-]*[A-Za-z0-9_])?$ ]] \
            || ! [[ "$ZONE_FILE" =~ ^db\.[A-Za-z0-9_][A-Za-z0-9._-]*$ ]] \
            || [[ "$ZONE_FILE" == *..* ]]; then
            log_warn "Skipping zone with an unexpected name or file: ${ZONE_NAME}"
            continue
        fi

        cat >> "$NAMED_CONF_LOCAL" << EOF

zone "${ZONE_NAME}" {
    type slave;
    file "${BIND_ZONES_DIR}/${ZONE_FILE}";
    primaries { ${MASTER_IP}; };
    allow-notify { ${MASTER_IP}; };
};
EOF
    done

    chown root:${BIND_GROUP} "${BIND_CONFIG_DIR}/named.conf.options"
    chown root:${BIND_GROUP} "$NAMED_CONF_LOCAL"
    chmod 644 "${BIND_CONFIG_DIR}/named.conf.options"
    chmod 644 "$NAMED_CONF_LOCAL"

    if [ "$DISTRO_FAMILY" == "rhel" ]; then
        cat > /etc/named.conf << 'NAMEDCONF'
include "/etc/named/named.conf.options";
include "/etc/named/named.conf.local";
zone "." IN { type hint; file "named.ca"; };
include "/etc/named.rfc1912.zones";
include "/etc/named.root.key";
NAMEDCONF
        chown root:${BIND_GROUP} /etc/named.conf
        chmod 644 /etc/named.conf
    fi

    log_info "Validating BIND configuration..."
    named-checkconf || {
        log_error "BIND configuration validation failed"
        exit 1
    }

    log_success "BIND slave configuration complete"
}

start_bind_slave() {
    log_info "Starting BIND..."

    systemctl enable $BIND_SERVICE
    systemctl restart $BIND_SERVICE

    sleep 3

    if ! systemctl is-active --quiet $BIND_SERVICE; then
        log_error "BIND failed to start"
        journalctl -u $BIND_SERVICE --no-pager -n 20
        exit 1
    fi

    log_success "BIND started successfully"
}

register_slave() {
    log_info "Registering slave with master..."

    SLAVE_IP=$(hostname -I | awk '{print $1}')
    SLAVE_HOSTNAME=$(hostname -f 2>/dev/null || hostname)

    # No ip_address: the master records the address this request comes from,
    # which is the one zone transfers will come from too. `hostname -I` lists
    # docker bridges and IPv6 addresses in no useful order.
    REGISTER_BODY=$(jq -n --arg host "$SLAVE_HOSTNAME" '{hostname: $host}')

    REGISTER_STATUS=$(curl -s -o /dev/null -w '%{http_code}' -X POST \
        "http://${MASTER_IP}/api/slaves/register" \
        -H "Content-Type: application/json" \
        -H "X-Slave-Token: ${MASTER_TOKEN}" \
        -d "$REGISTER_BODY")

    if [ "$REGISTER_STATUS" != "200" ]; then
        # A master older than this installer only reads the token from the body.
        REGISTER_BODY=$(jq -n --arg token "$MASTER_TOKEN" --arg ip "$SLAVE_IP" \
            --arg host "$SLAVE_HOSTNAME" '{token: $token, ip_address: $ip, hostname: $host}')
        REGISTER_STATUS=$(curl -s -o /dev/null -w '%{http_code}' -X POST \
            "http://${MASTER_IP}/api/slaves/register" \
            -H "Content-Type: application/json" \
            -d "$REGISTER_BODY")
    fi

    if [ "$REGISTER_STATUS" == "200" ]; then
        log_success "Slave registered"
    else
        log_error "Master refused the registration (HTTP ${REGISTER_STATUS})."
        log_error "This slave is NOT allowed to transfer zones yet. Generate a new"
        log_error "token on the master and run this installer again."
        exit 1
    fi
}

# Put the 5-minute heartbeat in root's crontab, replacing an earlier heartbeat
# line and the legacy zone-sync cron (the agent replaced it). Other entries stay.
install_heartbeat_cron() {
    local line="*/5 * * * * /usr/local/bin/dns-manager-heartbeat.sh"
    if ! command -v crontab >/dev/null 2>&1; then
        log_warn "crontab not found (install cron or cronie): the heartbeat is not scheduled."
        log_warn "Then add this line to root's crontab: $line"
        return 0
    fi
    # On a host with no crontab yet, `crontab -l` fails and grep -v selects
    # nothing, so the filter returns non-zero. Without `|| true`, set -e ended the
    # group before the echo and an EMPTY crontab was installed, silently.
    {
        crontab -l 2>/dev/null | grep -v -e dns-manager-heartbeat -e dns-manager-sync-zones || true
        echo "$line"
    } | crontab - 2>/dev/null || true
    if crontab -l 2>/dev/null | grep -qxF "$line"; then
        log_success "Heartbeat scheduled every 5 minutes (root crontab)"
    else
        log_warn "Could not add the heartbeat to root's crontab: the master will not see"
        log_warn "this slave's last-seen time. Add this line with 'crontab -e':"
        log_warn "  $line"
    fi
}

setup_slave_agent() {
    log_info "Setting up slave-agent (push from master) and heartbeat..."

    mkdir -p "$INSTALL_DIR"
    mkdir -p /var/log/dns-manager

    cat > "${INSTALL_DIR}/slave.conf" << EOF
MASTER_IP="${MASTER_IP}"
MASTER_URL="http://${MASTER_IP}"
NAMED_CONF_LOCAL="${BIND_CONFIG_DIR}/named.conf.local"
ZONES_DIR="${BIND_ZONES_DIR}"
AGENT_BIND="0.0.0.0"
AGENT_PORT="5001"
LOG_FILE="/var/log/dns-manager/sync.log"
EOF
    chmod 600 "${INSTALL_DIR}/slave.conf"
    chmod 750 "$INSTALL_DIR"

    # Shared token for master <-> slave-agent push.
    # If master didn't provide one (older master), agent will refuse to start
    # and the user can drop the token manually + restart the unit.
    if [ -n "${SLAVE_AGENT_TOKEN:-}" ]; then
        echo "${SLAVE_AGENT_TOKEN}" > "${INSTALL_DIR}/slave-agent.token"
        chmod 600 "${INSTALL_DIR}/slave-agent.token"
    fi

    # Heartbeat script (still useful for "last seen" in master UI)
    cat > /usr/local/bin/dns-manager-heartbeat.sh << 'EOF'
#!/bin/bash
source /opt/dns-manager/slave.conf
SLAVE_IP=$(hostname -I | awk '{print $1}')
AGENT_TOKEN=$(cat /opt/dns-manager/slave-agent.token 2>/dev/null)
curl -s -X POST "${MASTER_URL}/api/slaves/heartbeat" \
    -H "Content-Type: application/json" \
    -H "Authorization: Bearer ${AGENT_TOKEN}" \
    -d "{\"ip_address\": \"${SLAVE_IP}\"}" > /dev/null 2>&1
EOF
    chmod +x /usr/local/bin/dns-manager-heartbeat.sh

    install_heartbeat_cron
    rm -f /usr/local/bin/dns-manager-sync-zones.sh

    # Deploy the slave-agent (HTTP service that receives push from master)
    if [ -d "${TEMP_DIR}/slave-agent" ]; then
        mkdir -p "${INSTALL_DIR}/slave-agent"
        cp -r "${TEMP_DIR}/slave-agent/"* "${INSTALL_DIR}/slave-agent/"

        # Reuse master's venv if available; otherwise create a minimal one
        if [ ! -x "${INSTALL_DIR}/venv/bin/python" ]; then
            python3 -m venv "${INSTALL_DIR}/venv"
        fi
        "${INSTALL_DIR}/venv/bin/pip" install --upgrade pip > /dev/null
        "${INSTALL_DIR}/venv/bin/pip" install \
            -r "${INSTALL_DIR}/slave-agent/requirements.txt" > /dev/null

        install -m 644 "${TEMP_DIR}/configs/slave/slave-agent.service" \
            /etc/systemd/system/slave-agent.service

        if [ "$DISTRO_FAMILY" == "rhel" ]; then
            # /etc/named and /var/named/zones; never widen this to all of /etc.
            sed -i "s|-/var/lib/bind/zones|-${BIND_ZONES_DIR}|; s|-/etc/bind |-${BIND_CONFIG_DIR} |" \
                /etc/systemd/system/slave-agent.service
        fi

        systemctl daemon-reload
        systemctl enable slave-agent.service
        systemctl restart slave-agent.service
        sleep 2
        if systemctl is-active --quiet slave-agent.service; then
            log_success "slave-agent running on :5001 (reconciles with master on boot)"
        else
            log_warn "slave-agent failed to start — check 'journalctl -u slave-agent'"
        fi
    else
        log_warn "slave-agent source missing in repo — skipping push setup"
    fi
}

print_slave_summary() {
    SLAVE_IP=$(hostname -I | awk '{print $1}')

    echo ""
    echo -e "${GREEN}═══════════════════════════════════════════════════════════════${NC}"
    echo -e "${GREEN}        PRIVUM DNS Manager Slave - Installation Complete!      ${NC}"
    echo -e "${GREEN}═══════════════════════════════════════════════════════════════${NC}"
    echo ""
    echo -e "${CYAN}Slave Information:${NC}"
    echo "  Slave IP:  ${SLAVE_IP}"
    echo "  Master IP: ${MASTER_IP}"
    echo "  Status:    Active"
    echo ""
    echo -e "${CYAN}Service Management:${NC}"
    echo "  systemctl {start|stop|restart|status} ${BIND_SERVICE}"
    echo ""
    echo -e "${CYAN}Log Files:${NC}"
    echo "  BIND:     /var/log/named/named.log"
    echo "  Transfer: /var/log/named/transfer.log"
    echo ""
    echo -e "${CYAN}Verify Zone Transfer:${NC}"
    echo "  dig @localhost <zone-name> SOA"
    echo ""
    echo -e "${GREEN}═══════════════════════════════════════════════════════════════${NC}"
}

#===============================================================================
# Main
#===============================================================================

main() {
    print_banner
    check_root
    parse_arguments "$@"
    detect_distro

    if [ "$MODE" == "master" ]; then
        log_info "Installing PRIVUM DNS Manager (Master)..."
        install_dependencies_master
        require_python
        download_source
        configure_bind_master
        install_api
        create_admin_user
        build_frontend
        configure_nginx
        configure_firewall
        cleanup_temp
        generate_slave_token
        print_master_summary
    else
        log_info "Installing PRIVUM DNS Manager (Slave)..."
        install_dependencies_slave
        require_python
        download_source
        fetch_master_config
        configure_bind_slave
        start_bind_slave
        register_slave
        configure_firewall
        setup_slave_agent
        cleanup_temp
        print_slave_summary
    fi
}

# Run only when executed (bash install.sh, curl | bash). When sourced, as the
# installer tests do, just define the functions.
if ! (return 0 2>/dev/null); then
    main "$@"
fi
