# SPDX-FileCopyrightText: 2026 Mehmed Gürbüz and Linwas contributors
# SPDX-License-Identifier: GPL-3.0-or-later
# Additional terms (GPL-3.0 section 7): see NOTICE.md — keep this notice.
"""APT paket sorgulama (salt okunur, root gerekmez).

Paket kurulumu/kaldırma kuyruğa gider ve root helper üzerinden yapılır.
Bu modül yalnızca durum bilgisini okur.
"""

from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

# Çekirdek ve onu çeken üst paketler (Debian/Pardus: linux-image-amd64, linux-kbuild-*;
# Ubuntu: linux-generic-hwe-22.04, linux-modules-extra-*). linux-libc-dev çekirdek değildir.
_KERNEL_PACKAGE = re.compile(r"linux-(image|headers|modules|kbuild|generic|signed)(-.*)?")


def is_kernel_package(name: str) -> bool:
    return _KERNEL_PACKAGE.fullmatch(name) is not None


@dataclass(frozen=True)
class UpgradablePackage:
    name: str
    installed_version: str
    available_version: str
    is_security: bool
    source: str  # ör. "jammy-security", "yirmiuc-deb"


# Dil bağımsız: `name/source version arch [<herhangi metin>: old_version]`
# Pardus Türkçe çıktısı: "[şundan yükseltilebilir: X]"
# Ubuntu İngilizce çıktısı: "[upgradable from: X]"
# [^\]:]*  → köşeli parantez veya iki nokta içermeyen açıklama metni (dil bağımsız)
# Böylece "2:8.0.1" gibi epoch'lu sürümdeki ikinci ":" yanlış grupla eşleşmez.
_APT_LINE = re.compile(r"^([^/\s]+)/(\S+)\s+(\S+)\s+\S+\s+\[[^\]]:*[^\]:]*:\s*([^\]]+)\]")

_SECURITY_SOURCES = re.compile(r"security", re.IGNORECASE)
# Depo dosya adında güvenlik deposu: Debian/Ubuntu "…-security", Pardus "…/guvenlik"
_SECURITY_LIST = re.compile(r"security|guvenlik", re.IGNORECASE)
LISTS_DIR = Path("/var/lib/apt/lists")


def security_versions(lists_dir: Path | None = None) -> set[tuple[str, str]]:
    """Güvenlik depolarındaki (paket, sürüm) çiftleri. Pardus'un güvenlik deposu ana depoyla aynı
    dağıtım adını taşır (`apt list` ikisini ayıramaz), bu yüzden depo dosyalarına bakılır."""
    found: set[tuple[str, str]] = set()
    for path in (lists_dir or LISTS_DIR).glob("*_Packages"):
        if not _SECURITY_LIST.search(path.name):
            continue
        name = ""
        try:
            with path.open(encoding="utf-8", errors="replace") as lines:
                for line in lines:
                    if line.startswith("Package: "):
                        name = line[9:].strip()
                    elif line.startswith("Version: ") and name:
                        found.add((name, line[9:].strip()))
        except OSError:
            continue
    return found


def _is_security(source: str) -> bool:
    """Kaynak dizesindeki herhangi bir bileşen 'security' içeriyorsa True döner."""
    return bool(_SECURITY_SOURCES.search(source))


def list_upgradable() -> list[UpgradablePackage]:
    """Güncellenebilir paketlerin listesini döner.

    APT önbelleği eski olabilir; `apt-get update` çalıştırılmaz.
    Hata durumunda boş liste döner.
    """
    try:
        result = subprocess.run(
            ["apt", "list", "--upgradable"],
            capture_output=True,
            text=True,
            timeout=30,
            shell=False,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return []

    packages: list[UpgradablePackage] = []
    secure = security_versions()
    for line in result.stdout.splitlines():
        m = _APT_LINE.match(line.strip())
        if not m:
            continue
        name, source, available, installed = m.groups()
        packages.append(
            UpgradablePackage(
                name=name,
                installed_version=installed.strip(),
                available_version=available,
                is_security=_is_security(source) or (name, available) in secure,
                source=source,
            )
        )
    return packages


def count_upgradable() -> tuple[int, int]:
    """(toplam, güvenlik) güncelleme sayısını döner."""
    pkgs = list_upgradable()
    security = sum(1 for p in pkgs if p.is_security)
    return len(pkgs), security


def apt_cache_age_hours() -> float | None:
    """APT önbelleğinin kaç saat önce güncellendiğini döner; bilinmiyorsa None."""
    cache_file = Path("/var/cache/apt/pkgcache.bin")
    if not cache_file.exists():
        return None
    try:
        mtime = cache_file.stat().st_mtime
        age = (datetime.now().timestamp() - mtime) / 3600
        return round(age, 1)
    except OSError:
        return None
