#!/bin/bash
# Runs inside a throwaway Debian or Ubuntu container (see run.sh): installs BIND,
# starts named with the master template and runs bind_test.py against it.
set -e
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq >/dev/null && apt-get install -y -qq bind9 bind9-utils bind9-dnsutils python3-venv >/dev/null 2>&1
mkdir -p /work && tar -C /src --exclude=node_modules --exclude=.git --exclude=dist -cf - . | tar -C /work -xf - && cd /work
python3 -m venv /venv && /venv/bin/pip install -q -r web-manager/requirements.txt -r slave-agent/requirements.txt
mkdir -p /var/lib/bind/zones /opt/dns-manager /var/lib/dns-manager/backups /run/named
rndc-confgen -a -k rndc-key -c /etc/bind/rndc.key >/dev/null 2>&1
chown root:bind /etc/bind/rndc.key; chmod 640 /etc/bind/rndc.key
sed "s|{{RNDC_KEY_PATH}}|/etc/bind/rndc.key|g" configs/bind/named.conf.local.master.template > /etc/bind/named.conf.local
chown -R bind:bind /var/lib/bind /run/named
named-checkconf && echo CHECKCONF_BASE_OK
named -u bind && sleep 2 && rndc status | head -2
export DNS_MASTER_HOST=127.0.0.1 DATABASE_URL=sqlite:////tmp/it.db ADMIN_INITIAL_PASSWORD='InitialPassw0rd!!' DNS_MASTER_IP=192.0.2.10 BACKUP_PATH=/var/lib/dns-manager/backups
cd web-manager && /venv/bin/python /work/tests/integration/bind_test.py
