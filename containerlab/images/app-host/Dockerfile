# An application host in the app_policy lab (spec 019 research R6): nftables
# as its host firewall, sshd for snapl, socat for a provider's listeners.
# Built locally by `uv run invoke dev.lab-images`; the build context is
# containerlab/images/.
FROM alpine:3.23@sha256:469c9ea410b9215eaee7976ba6c0639039b444be8e5d638f7abbada189971eb2

RUN apk add --no-cache nftables openssh-server socat curl sudo tini \
 && adduser -D -s /bin/sh snapl \
 && echo 'snapl:*' | chpasswd -e

COPY common/sshd_config /etc/ssh/sshd_config
COPY --chmod=0440 common/sudoers /etc/sudoers.d/snapl
COPY --chmod=0755 common/snapl-start.sh /usr/local/bin/snapl-start

ENTRYPOINT ["/sbin/tini", "--", "/usr/local/bin/snapl-start"]
CMD ["tail", "-f", "/dev/null"]
