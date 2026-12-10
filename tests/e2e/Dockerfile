# A minimal Debian/Ubuntu host with systemd as PID 1, for tests/e2e/run.sh.
# Deliberately bare: systemd, curl and CA certificates only, like a minimal
# server installed as root. Anything else the product needs must come from
# install.sh itself, so do not add packages here to make a run pass.
#
# policy-rc.d is removed because Docker base images use it to stop package
# scripts from starting services, which a real host does not do.
ARG BASE=debian:13
FROM ${BASE}
ENV container=docker
RUN apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
        systemd systemd-sysv curl ca-certificates \
    && rm -f /lib/systemd/system/multi-user.target.wants/getty* /usr/sbin/policy-rc.d \
    && apt-get clean && rm -rf /var/lib/apt/lists/*
STOPSIGNAL SIGRTMIN+3
CMD ["/sbin/init"]
