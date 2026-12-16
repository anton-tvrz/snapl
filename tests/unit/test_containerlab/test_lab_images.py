"""The app_policy lab's two local images (spec 019 T008, research R6).

Read as text: building them needs Docker, which unit tests never touch. The
build itself is checked on the Mac (T017).
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

IMAGES = Path(__file__).parents[3] / "containerlab" / "images"
APP_HOST = IMAGES / "app-host" / "Dockerfile"
FW = IMAGES / "fw" / "Dockerfile"
SSHD_CONFIG = IMAGES / "common" / "sshd_config"
START = IMAGES / "common" / "snapl-start.sh"
SUDOERS = IMAGES / "common" / "sudoers"

_DIGEST = re.compile(r"@sha256:[0-9a-f]{64}$")


def _from(dockerfile: Path) -> str:
    [line] = [line for line in dockerfile.read_text().splitlines() if line.startswith("FROM ")]
    return line.removeprefix("FROM ").strip()


def _apk_add(dockerfile: Path) -> set[str]:
    text = dockerfile.read_text().replace("\\\n", " ")
    packages: set[str] = set()
    for match in re.finditer(r"apk add ([^&\n]+)", text):
        packages |= {word for word in match.group(1).split() if not word.startswith("-")}
    return packages


@pytest.mark.parametrize("dockerfile", [APP_HOST, FW], ids=["app-host", "fw"])
def test_the_base_image_is_pinned_by_digest(dockerfile: Path) -> None:
    assert _DIGEST.search(_from(dockerfile)), f"pin {dockerfile.parent.name}'s base by digest"


def test_app_host_is_alpine_with_nft_sshd_socat_and_curl() -> None:
    assert _from(APP_HOST).startswith("alpine:")
    assert {"nftables", "openssh-server", "socat", "curl", "sudo", "tini"} <= _apk_add(APP_HOST)


def test_fw_is_frr_with_nft_and_sshd() -> None:
    assert _from(FW).startswith("quay.io/frrouting/frr:")
    assert {"nftables", "openssh-server", "sudo"} <= _apk_add(FW)


def test_fw_turns_on_bgpd() -> None:
    """FRR's image ships every daemon but zebra off; fw-01 peers eBGP with dc-leaf."""
    assert "bgpd=yes" in FW.read_text()


@pytest.mark.parametrize("dockerfile", [APP_HOST, FW], ids=["app-host", "fw"])
def test_both_create_user_snapl_with_no_password(dockerfile: Path) -> None:
    text = dockerfile.read_text()
    assert "adduser -D" in text
    assert "snapl" in text
    # A locked account ("!") refuses even key logins; "*" has no password and is not locked.
    assert "snapl:*" in text


@pytest.mark.parametrize("dockerfile", [APP_HOST, FW], ids=["app-host", "fw"])
def test_both_install_the_shared_sshd_config_sudoers_and_start_script(dockerfile: Path) -> None:
    text = dockerfile.read_text()
    assert "common/sshd_config /etc/ssh/sshd_config" in text
    assert "common/sudoers /etc/sudoers.d/snapl" in text
    assert "common/snapl-start.sh /usr/local/bin/snapl-start" in text
    assert '"/usr/local/bin/snapl-start"' in text


def test_sshd_is_key_only_for_snapl() -> None:
    lines = {line.strip() for line in SSHD_CONFIG.read_text().splitlines()}
    assert {
        "PasswordAuthentication no",
        "KbdInteractiveAuthentication no",
        "PermitRootLogin no",
        "PubkeyAuthentication yes",
        "AllowUsers snapl",
    } <= lines


def test_snapl_may_run_nft_as_root_and_nothing_else() -> None:
    rules = [line for line in SUDOERS.read_text().splitlines() if line.strip() and not line.startswith("#")]
    assert rules == ["snapl ALL=(root) NOPASSWD: /usr/sbin/nft"]


def test_the_start_script_installs_the_key_starts_sshd_and_the_listeners() -> None:
    text = START.read_text()
    assert "/etc/snapl/authorized_keys" in text
    assert "/home/snapl/.ssh/authorized_keys" in text
    assert "ssh-keygen -A" in text
    assert "/usr/sbin/sshd" in text
    assert "SNAPL_LISTEN" in text
    assert "socat TCP-LISTEN" in text
    assert text.rstrip().endswith('exec "$@"')
