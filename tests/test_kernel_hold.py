# SPDX-FileCopyrightText: 2026 Mehmed Gürbüz and Linwas contributors
# SPDX-License-Identifier: GPL-3.0-or-later
# Additional terms (GPL-3.0 section 7): see NOTICE.md — keep this notice.
"""Çekirdek güncellemesi yalnızca onayla: paket tanıma, bekletme dosyası, /boot hesabı."""

from __future__ import annotations

import pytest

from linwas.backend import bootspace
from linwas.backend.packages import UpgradablePackage, is_kernel_package
from linwas.core import autoupdate
from linwas.core.whitelist import ValidationError, validate


@pytest.mark.parametrize(
    "name",
    [
        "linux-image-amd64",
        "linux-headers-amd64",
        "linux-image-6.12.118+deb13-amd64",
        "linux-kbuild-6.12.118+deb13",
        "linux-generic-hwe-22.04",
        "linux-modules-extra-6.8.0-40-generic",
        "linux-signed-generic",
    ],
)
def test_kernel_packages(name):
    assert is_kernel_package(name)


@pytest.mark.parametrize("name", ["linux-libc-dev", "linux-firmware", "libc6", "util-linux"])
def test_not_kernel_packages(name):
    assert not is_kernel_package(name)


def _pkg(name: str, old: str = "1", new: str = "2") -> UpgradablePackage:
    return UpgradablePackage(name, old, new, False, "trixie")


def test_kernel_held_and_hold_file(tmp_path, monkeypatch):
    monkeypatch.setattr(autoupdate, "APT_PREFERENCES", tmp_path / "missing")
    pending = [_pkg("linux-image-amd64", "6.12.117-1", "6.12.118-1"), _pkg("libc6")]
    held = autoupdate.kernel_held(pending)
    assert [p.name for p in held] == ["linux-image-amd64"]

    pin = tmp_path / "state" / "hold.pref"
    opts = autoupdate.hold_file(held, pin)
    assert opts == ["-o", f"Dir::Etc::Preferences={pin}"]
    assert "Package: linux-image-amd64\nPin: version 6.12.117-1" in pin.read_text()
    assert autoupdate.hold_file([], tmp_path / "none.pref") == []
    assert not (tmp_path / "none.pref").exists()


def test_update_all_kernel_param():
    assert validate("package.update_all", {}) == {}
    assert validate("package.update_all", {"kernel": "true"}) == {"kernel": "true"}
    with pytest.raises(ValidationError):
        validate("package.update_all", {"kernel": "yes; rm"})


def test_needed_counts_temporary_initrd(tmp_path, monkeypatch):
    # Gerçek olay: 456 MB /boot, 144 MB initrd. Yeni çekirdek + yeniden üretilen görüntünün
    # geçici kopyası birlikte sığmalı
    release = "6.12.117+deb13-amd64"
    (tmp_path / f"vmlinuz-{release}").write_bytes(b"x" * 10)
    (tmp_path / f"initrd.img-{release}").write_bytes(b"x" * 100)
    monkeypatch.setattr(bootspace, "BOOT", tmp_path)
    monkeypatch.setattr(bootspace, "root_on_removable", lambda: False)
    status = bootspace.status(with_info=False)
    assert status.needed == int(110 * bootspace.MARGIN) + 100
