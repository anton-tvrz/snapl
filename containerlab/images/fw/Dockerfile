# The app_policy lab's network firewall, fw-01 (spec 019 research R6): FRR for
# its eBGP session with dc-leaf, nftables as the stateful firewall, sshd for
# snapl. Built locally by `uv run invoke dev.lab-images`; the build context is
# containerlab/images/. Forwarding is switched on by the topology (sysctls).
FROM quay.io/frrouting/frr:10.7.1@sha256:e995beaa50fdc9edb35eadcfefa29b7f062cc06f2b812613789b68fa541554d2

RUN apk add --no-cache nftables openssh-server sudo \
 && adduser -D -s /bin/sh snapl \
 && echo 'snapl:*' | chpasswd -e \
 && sed -i 's/^bgpd=no/bgpd=yes/' /etc/frr/daemons

COPY common/sshd_config /etc/ssh/sshd_config
COPY --chmod=0440 common/sudoers /etc/sudoers.d/snapl
COPY --chmod=0755 common/snapl-start.sh /usr/local/bin/snapl-start

# FRR's own entrypoint is tini and its command docker-start; snapl-start runs first.
ENTRYPOINT ["/sbin/tini", "--", "/usr/local/bin/snapl-start"]
CMD ["/usr/lib/frr/docker-start"]
