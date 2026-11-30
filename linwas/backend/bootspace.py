# SPDX-FileCopyrightText: 2026 Mehmed Gürbüz and Linwas contributors
# SPDX-License-Identifier: GPL-3.0-or-later
# Additional terms (GPL-3.0 section 7): see NOTICE.md — keep this notice.
"""Açılış alanı (/boot): doluluk, kurulu çekirdekler ve her çekirdeğin bilgi dosyası (salt okunur).

Ayrı ve küçük bir /boot bölümünde iki çekirdek sığar ama yeni çekirdek kurulurken üçüncüsüne yer
kalmaz; güncelleme yarıda kalır. Çözümler (root işlemleri helper'da):
- `kernel.remove`: çalışan ve en yeni dışındaki bir çekirdeği kaldırır.
- `boot.small_initramfs`: açılış görüntüsüne yalnızca bu bilgisayarın sürücülerini koyar
  (initramfs-tools `MODULES=dep`, initramfs.conf(5)); görüntü genellikle birkaç kat küçülür.

Çekirdek bilgisi Debian paketinin kendi belgelerinden okunur:
`/usr/share/doc/linux-image-<sürüm>/changelog.gz` ve `NEWS.Debian.gz`.
"""

from __future__ import annotations

import gzip
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path

BOOT = Path("/boot")
DOC_DIR = Path("/usr/share/doc")
SMALL_CONF = Path("/etc/initramfs-tools/conf.d/linwas-small-boot")
INITRAMFS_CONF = Path("/etc/initramfs-tools/initramfs.conf")
# Yeni çekirdek kurulurken eski ve yeni dosyalar bir arada durur; yanında küçük bir pay bırakılır
MARGIN = 1.1
_RE_VERSION = re.compile(r"^[0-9][0-9A-Za-z.+~-]{0,63}$")
_RE_HEADER = re.compile(r"^(\S+) \(([^)]+)\) ([^;]+); urgency=(\w+)")
_KERNEL_FILES = ("vmlinuz-{}", "initrd.img-{}", "System.map-{}", "config-{}")


@dataclass
class KernelInfo:
    """Çekirdek paketinin kendi bilgi dosyasından en son kayıt."""

    version: str  # paket sürümü, ör. 6.12.115-2
    suite: str  # ör. trixie-security
    urgency: str  # low / medium / high
    date: str  # kayıt tarihi (RFC 2822)
    highlights: list[str] = field(default_factory=list)  # ilk birkaç madde
    news: str = ""  # bu çekirdek dizisine ait önemli duyuru (NEWS.Debian)

    @property
    def security(self) -> bool:
        return "security" in self.suite or self.urgency in ("high", "critical", "emergency")


@dataclass
class Kernel:
    release: str  # uname -r biçimi, ör. 6.12.115+deb13.1-amd64
    size: int  # /boot'ta kapladığı bayt
    installed_at: float  # vmlinuz dosyasının zamanı
    running: bool = False
    newest: bool = False
    info: KernelInfo | None = None

    @property
    def package(self) -> str:
        return f"linux-image-{self.release}"

    @property
    def removable(self) -> bool:
        # En yeni kaldırılırsa linux-image-amd64 gibi üst paket de gider: güncellemeler durur
        return not self.running and not self.newest


@dataclass
class BootStatus:
    separate: bool  # /boot ayrı bölüm mü
    total: int
    free: int
    needed: int  # yeni bir çekirdeğin kaplayacağı tahmini alan
    kernels: list[Kernel]
    small_image: bool  # Linwas'ın küçük açılış görüntüsü ayarı açık mı
    modules_setting: str  # initramfs.conf'taki MODULES değeri
    removable_root: bool  # kök dosya sistemi USB gibi çıkarılabilir bir diskte mi

    @property
    def fits_new_kernel(self) -> bool:
        return not self.separate or self.free >= self.needed

    @property
    def running(self) -> Kernel | None:
        return next((k for k in self.kernels if k.running), None)


def _run(cmd: list[str], timeout: int = 15) -> str:
    env = {**os.environ, "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8"}
    try:
        r = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout, shell=False, env=env
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return r.stdout


def valid_release(release: str) -> bool:
    return bool(_RE_VERSION.match(release))


def version_key(release: str) -> list[tuple[int, str]]:
    """Sürüm karşılaştırma anahtarı: sayılar sayı olarak (6.12.115 > 6.12.99)."""
    return [(int(p), "") if p.isdigit() else (-1, p) for p in re.findall(r"\d+|[A-Za-z]+", release)]


def parse_changelog(text: str, max_items: int = 5, max_entries: int = 3) -> KernelInfo | None:
    """Debian changelog'unun ilk kaydı (sürüm, depo, aciliyet, tarih) ve öne çıkan maddeler.

    İmzalı çekirdekte ilk kayıt yalnızca "Sign kernel…" der; maddeler sonraki birkaç kayıttan
    toplanır. Başka mimarilere özel satırlar ([s390x] gibi) atlanır."""
    info: KernelInfo | None = None
    entries = 0
    collecting = False  # son madde alındı mı (alt satırdaki devamı eklenir)
    for line in text.splitlines():
        head = _RE_HEADER.match(line)
        if head:
            entries += 1
            if entries > max_entries or (info and len(info.highlights) >= max_items):
                break
            if info is None:
                info = KernelInfo(head.group(2), head.group(3).strip(), head.group(4), "")
            continue
        if info is None:
            continue
        if line.startswith(" -- "):
            info.date = info.date or line.partition(">")[2].strip()
            continue
        item = line.strip()
        if not item.startswith(("* ", "- ")):
            # Uzun madde alt satırda sürer
            if collecting and item:
                info.highlights[-1] += " " + item
            else:
                collecting = False
            continue
        collecting = False
        entry = item[2:].strip()
        skip = re.match(r"\[(?!amd64)", entry) or entry.startswith(("Sign kernel from", "http"))
        if skip or entry.endswith(":") or len(info.highlights) >= max_items:
            continue
        info.highlights.append(entry.removeprefix("[amd64] "))
        collecting = True
    return info


def parse_news(text: str, release: str) -> str:
    """NEWS.Debian'dan yalnızca bu çekirdek dizisine (ör. 6.12) ait en son duyuru."""
    series = ".".join(release.split(".")[:2])
    blocks = re.split(r"\n(?=\S)", text.strip())
    for block in blocks:
        head = _RE_HEADER.match(block)
        if head and head.group(2).startswith(series + ".") or (head and head.group(2) == series):
            body = [ln.strip() for ln in block.splitlines()[1:] if not ln.startswith(" -- ")]
            return "\n".join(ln for ln in body if ln).strip()
    return ""


def _read_gz(path: Path, limit: int = 200_000) -> str:
    try:
        with gzip.open(path, "rt", encoding="utf-8", errors="replace") as f:
            return f.read(limit)
    except (OSError, EOFError):
        return ""


def kernel_info(release: str, doc_dir: Path | None = None) -> KernelInfo | None:
    doc = (doc_dir or DOC_DIR) / f"linux-image-{release}"
    info = parse_changelog(_read_gz(doc / "changelog.gz"))
    if info is not None:
        info.news = parse_news(_read_gz(doc / "NEWS.Debian.gz"), release)
    return info


def installed_kernels(boot: Path | None = None, running: str | None = None) -> list[Kernel]:
    boot = boot or BOOT
    running = running if running is not None else os.uname().release
    kernels = []
    for vmlinuz in boot.glob("vmlinuz-*"):
        release = vmlinuz.name.removeprefix("vmlinuz-")
        if not valid_release(release):
            continue
        size = 0
        for pattern in _KERNEL_FILES:
            path = boot / pattern.format(release)
            size += path.stat().st_size if path.exists() else 0
        kernels.append(Kernel(release, size, vmlinuz.stat().st_mtime, running=release == running))
    kernels.sort(key=lambda k: version_key(k.release))
    if kernels:
        kernels[-1].newest = True
    return kernels


def modules_setting(conf: Path | None = None, small: Path | None = None) -> str:
    """Geçerli MODULES değeri; conf.d dosyası ana ayarı ezer (initramfs.conf(5))."""
    value = "most"
    for path in (conf or INITRAMFS_CONF, small or SMALL_CONF):
        try:
            for line in path.read_text(encoding="utf-8").splitlines():
                if line.strip().startswith("MODULES="):
                    value = line.split("=", 1)[1].strip().strip("\"'")
        except OSError:
            continue
    return value


def root_on_removable() -> bool:
    """Kök dosya sisteminin altındaki disklerden biri USB ise True (LVM/şifreleme aşılarak)."""
    source = _run(["findmnt", "-no", "SOURCE", "/"]).strip()
    if not source.startswith("/dev/"):
        return False
    return "usb" in _run(["lsblk", "-snlo", "TRAN", source]).split()


def status(with_info: bool = True) -> BootStatus:
    kernels = installed_kernels()
    if with_info:
        for kernel in kernels:
            kernel.info = kernel_info(kernel.release)
    usage = shutil.disk_usage(BOOT) if BOOT.exists() else None
    biggest = max((k.size for k in kernels), default=0)
    # update-initramfs yeni görüntüyü önce eskisinin yanına yazar: bir görüntü kadar geçici yer
    initrds = (BOOT / f"initrd.img-{k.release}" for k in kernels)
    temp = max((p.stat().st_size for p in initrds if p.exists()), default=0)
    return BootStatus(
        separate=BOOT.is_mount(),
        total=usage.total if usage else 0,
        free=usage.free if usage else 0,
        needed=int(biggest * MARGIN) + temp,
        kernels=kernels,
        small_image=SMALL_CONF.exists(),
        modules_setting=modules_setting(),
        removable_root=root_on_removable(),
    )


def days_since(timestamp: float, now: float | None = None) -> int:
    return max(0, int(((now or time.time()) - timestamp) // 86400))
