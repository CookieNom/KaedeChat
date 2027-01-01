# Copy only signed virus definitions. No Debian libraries or executables.
FROM clamav/clamav:1.5.5-debian@sha256:e5e9d956ed5e67841bb82c082f65ffd0057b15d70cbcf3a4524ce2f2ce8fd72e AS definitions
FROM ubuntu:26.04@sha256:a8417def3fc37c2d8cf513fe69ef871d415a45a27847779fae461c5047710edd
# The Ubuntu base ships a standalone Pebble supervisor. The entrypoint
# supervises both daemons directly and needs no additional service manager.
RUN rm -f /usr/bin/pebble \
    && export DEBIAN_FRONTEND=noninteractive \
    && apt-get update --error-on=any \
    && apt-get upgrade -y --no-install-recommends \
    && apt-get install -y --no-install-recommends \
        ca-certificates clamav-daemon clamav-freshclam clamdscan \
    && rm -rf /var/lib/apt/lists/* \
    && dpkg --compare-versions "$(dpkg-query -W -f='${Version}' libxml2-16)" ge 2.11.0 \
    && userdel ubuntu && groupmod -g 1000 clamav && usermod -u 1000 -g 1000 clamav \
    && chown 1000:1000 /var/lib/clamav
COPY --from=definitions /var/lib/clamav/*.cvd /var/lib/clamav/*.cvd.sign /opt/definitions/
COPY clamd.conf freshclam.conf /etc/clamav/
COPY --chmod=755 start /usr/local/bin/start-scanner
USER 1000:1000
EXPOSE 3310
HEALTHCHECK --start-period=120s --interval=15s --timeout=5s CMD ["clamdscan", "--ping=1"]
ENTRYPOINT ["/usr/local/bin/start-scanner"]
