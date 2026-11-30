# SPDX-FileCopyrightText: 2026 Mehmed Gürbüz and Linwas contributors
# SPDX-License-Identifier: GPL-3.0-or-later
# Additional terms (GPL-3.0 section 7): see NOTICE.md — keep this notice.
"""Otomatik güncelleme (Güncelleme merkezi, kararlar.md).

Linwas'ın systemd zamanlayıcısı (linwas-autoupdate.timer) günde bir kez bu modülü root olarak
çalıştırır: `python -I -m linwas.core.autoupdate`. Dışarıdan parametre almaz; yalnızca root'a ait
ayar dosyasını okur. Ayarı arayüz, root helper'ın `autoupdate.configure` işlemiyle yazar.

Kurulan: dağıtım deposundaki güncellemeler (`apt-get upgrade`; yeni paket kurmaz, kaldırmaz —
yeni çekirdek serisi ve sürücü değişikliği bu yüzden kurulmaz) ve Flatpak uygulamaları (sistem
geneli + her kullanıcının kendi kurulumu). Firmware'e dokunulmaz.
Beklenir: pilde (ya da pil %30'un altındayken), ölçülü bağlantıda, duraklatılmışken.

Arayüz ayarı, durumu ve geçmişi buradaki okuma işlevleriyle (root gerektirmeden) okur.
"""

from __future__ import annotations

import fcntl
import json
import os
import pwd
import re
import shutil
import subprocess
import sys
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

CONFIG_PATH = Path("/etc/linwas/autoupdate.json")
STATE_DIR = Path("/var/lib/linwas-autoupdate")
STATE_FILE = STATE_DIR / "state.json"
LOCK_FILE = Path("/run/linwas-autoupdate.lock")
TIMER_UNITS = (
    Path("/usr/lib/systemd/system/linwas-autoupdate.timer"),
    Path("/lib/systemd/system/linwas-autoupdate.timer"),
)
POWER_DIR = Path("/sys/class/power_supply")
MAX_PAUSE_WEEKS = 5
MIN_BATTERY = 30
SNAPSHOT_COMMENT = "Linwas otomatik güncelleme"
SNAPSHOTS_TO_KEEP = 3
PIN_FILE = STATE_DIR / "hold.pref"
APT_PREFERENCES = Path("/etc/apt/preferences")
_FLATPAK_REF = re.compile(r"(app|runtime)/[A-Za-z][\w.-]*/[\w-]+/[\w.-]+")
_PKG_NAME = re.compile(r"[a-z0-9][a-z0-9.+\-]+")

_APT_ENV = {"DEBIAN_FRONTEND": "noninteractive", "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8"}
# Linwas::Auto=1 apt geçmişinde kaydı "otomatik" diye işaretler (backend/update_history.py)
_APT_OPTS = [
    "-o",
    "Linwas::Auto=1",
    "-o",
    "DPkg::Lock::Timeout=600",
    "-o",
    "Dpkg::Options::=--force-confdef",
    "-o",
    "Dpkg::Options::=--force-confold",
]


# --- Ayar ---


@dataclass
class AutoUpdateConfig:
    enabled: bool = True
    paused_until: str = ""  # ISO 8601 (UTC); boşsa duraklatılmamış
    snapshot: bool = True
    dl_limit_kb: int = 0  # güncelleme indirme sınırı (KB/sn); 0 = sınırsız
    # Uygulama seçimi: "all" = hepsi, "except" = apps dışındakiler, "only" = yalnızca apps
    selection: str = "all"
    apps: list[str] = field(default_factory=list)  # "apt:<paket>" | "flatpak:<kimlik>"
    # "only" kipinde güvenlik güncellemeleri ve sistem bileşenleri (uygulama olmayanlar) de kurulur
    always_security: bool = True


def _clean_apps(items: object) -> list[str]:
    from linwas.core.whitelist import ValidationError, validate_app_ref

    clean: list[str] = []
    for item in items if isinstance(items, list) else []:
        try:
            if isinstance(item, str) and validate_app_ref(item) not in clean:
                clean.append(item)
        except ValidationError:
            continue
    return clean


def load_config(path: Path = CONFIG_PATH) -> AutoUpdateConfig:
    from linwas.core.whitelist import AUTOUPDATE_SELECTIONS

    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return AutoUpdateConfig()
    if not isinstance(data, dict):
        return AutoUpdateConfig()
    selection = data.get("selection")
    return AutoUpdateConfig(
        enabled=data.get("enabled", True) is not False,
        paused_until=data.get("paused_until") if isinstance(data.get("paused_until"), str) else "",
        snapshot=data.get("snapshot", True) is not False,
        dl_limit_kb=limit if isinstance(limit := data.get("dl_limit_kb"), int) and limit > 0 else 0,
        selection=selection if selection in AUTOUPDATE_SELECTIONS else "all",
        apps=_clean_apps(data.get("apps")),
        always_security=data.get("always_security", True) is not False,
    )


def config_with(
    current: AutoUpdateConfig,
    enabled: bool,
    snapshot: bool,
    pause_weeks: int,
    now: datetime | None = None,
    dl_limit_kb: int | None = None,
    selection: str | None = None,
    apps: list[str] | None = None,
    always_security: bool | None = None,
) -> AutoUpdateConfig:
    """Yeni ayar: pause_weeks -1 = duraklatmayı olduğu gibi bırak, 0 = devam et, 1–5 = hafta.
    None verilen alanlar olduğu gibi kalır."""
    if pause_weeks < 0:
        paused = current.paused_until
    elif pause_weeks == 0:
        paused = ""
    else:
        now = now or datetime.now(timezone.utc)
        weeks = min(pause_weeks, MAX_PAUSE_WEEKS)
        paused = (now + timedelta(weeks=weeks)).isoformat(timespec="seconds")
    return AutoUpdateConfig(
        enabled=enabled,
        paused_until=paused,
        snapshot=snapshot,
        dl_limit_kb=current.dl_limit_kb if dl_limit_kb is None else dl_limit_kb,
        selection=current.selection if selection is None else selection,
        apps=current.apps if apps is None else _clean_apps(apps),
        always_security=current.always_security if always_security is None else always_security,
    )


def app_ref(source: str, app_id: str) -> str:
    """Kurulu program → seçim öğesi ("third-party" de APT paketidir)."""
    return f"flatpak:{app_id}" if source == "flatpak" else f"apt:{app_id}"


def is_auto(cfg: AutoUpdateConfig, ref: str) -> bool:
    """Bu program otomatik güncellenir mi (seçim kipine göre)."""
    if cfg.selection == "except":
        return ref not in cfg.apps
    if cfg.selection == "only":
        return ref in cfg.apps
    return True


def with_app(cfg: AutoUpdateConfig, ref: str, auto: bool) -> AutoUpdateConfig:
    """Tek programın anahtarı (Kurulu programlar). Kipi kullanıcı düşünmesin diye:
    "all" kipinde kapatılan program kipi "except"e çevirir; liste o programla yeniden başlar
    (eski kipten kalan liste istemeden hariç tutulmasın)."""
    apps = [a for a in cfg.apps if a != ref]
    if cfg.selection == "only":
        return replace(cfg, apps=[*apps, ref] if auto else apps)
    if cfg.selection == "except":
        return replace(cfg, apps=apps if auto else [*apps, ref])
    return cfg if auto else replace(cfg, selection="except", apps=[ref])


def write_config(cfg: AutoUpdateConfig, path: Path = CONFIG_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o755)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(asdict(cfg), indent=2) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o644)
    tmp.replace(path)


def paused_until(cfg: AutoUpdateConfig, now: datetime | None = None) -> datetime | None:
    """Duraklatma süresi dolmadıysa bitiş anı; değilse None."""
    if not cfg.paused_until:
        return None
    try:
        until = datetime.fromisoformat(cfg.paused_until)
    except ValueError:
        return None
    if until.tzinfo is None:
        until = until.replace(tzinfo=timezone.utc)
    return until if until > (now or datetime.now(timezone.utc)) else None


def timer_installed() -> bool:
    return any(p.is_file() for p in TIMER_UNITS)


# --- Koşullar ---


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def on_battery(power_dir: Path = POWER_DIR) -> bool:
    """Prize takılı değilse ya da pil şarj olmuyorken %30'un altındaysa True."""
    if not power_dir.is_dir():
        return False
    # USB-C ile şarj eden dizüstülerde güç kaynağı "USB" türünde görünür
    mains = [d for d in power_dir.iterdir() if _read(d / "type") in ("Mains", "USB")]
    batteries = [d for d in power_dir.iterdir() if _read(d / "type") == "Battery"]
    if mains and not any(_read(d / "online") == "1" for d in mains):
        return True
    for bat in batteries:
        level = _read(bat / "capacity")
        charging = _read(bat / "status") in ("Charging", "Full")
        if level.isdigit() and int(level) < MIN_BATTERY and not charging:
            return True
    return False


def parse_metered(out: str) -> bool:
    """`busctl get-property … Metered` çıktısı ("u 4"): 1 = evet, 3 = tahminen evet."""
    parts = out.split()
    return len(parts) == 2 and parts[0] == "u" and parts[1] in ("1", "3")


def is_metered() -> bool:
    """NetworkManager'a göre bağlantı ölçülü mü (NM yoksa False)."""
    try:
        r = subprocess.run(
            [
                "busctl",
                "get-property",
                "org.freedesktop.NetworkManager",
                "/org/freedesktop/NetworkManager",
                "org.freedesktop.NetworkManager",
                "Metered",
            ],
            capture_output=True,
            text=True,
            timeout=10,
            shell=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return r.returncode == 0 and parse_metered(r.stdout)


def _version_key(text: str) -> list:
    return [int(p) if p.isdigit() else p for p in re.split(r"(\d+)", text)]


def reboot_required(
    running: str | None = None,
    modules_dir: Path = Path("/lib/modules"),
    flag: Path = Path("/run/reboot-required"),
) -> bool:
    """Ubuntu'nun bayrak dosyası ya da çalışan çekirdekten yeni kurulu çekirdek varsa True."""
    if flag.exists():
        return True
    running = running or os.uname().release
    try:
        kernels = [d.name for d in modules_dir.iterdir() if d.is_dir()]
    except OSError:
        return False
    if not kernels or running not in kernels:
        return False
    flavour = running.rsplit("-", 1)[-1] if "-" in running else ""
    same = [k for k in kernels if not flavour or k.endswith("-" + flavour)]
    newest = max(same, key=_version_key)
    return newest != running and Path("/boot", f"vmlinuz-{newest}").exists()


def scheduled_reboot(path: Path = Path("/run/systemd/shutdown/scheduled")) -> datetime | None:
    """`shutdown -r SS:DD` ile planlanmış yeniden başlatma anı (systemd; yoksa None)."""
    fields = dict(line.split("=", 1) for line in _read(path).splitlines() if "=" in line)
    if fields.get("MODE") != "reboot" or not fields.get("USEC", "").isdigit():
        return None
    return datetime.fromtimestamp(int(fields["USEC"]) / 1_000_000, tz=timezone.utc)


# --- Durum ---


@dataclass
class AutoUpdateState:
    last_run: str = ""  # ISO 8601
    result: str = ""  # "updated" | "up_to_date" | "failed" | "skipped"
    reason: str = ""  # atlandıysa: "disabled" | "paused" | "battery" | "metered"
    packages: list[list[str]] = field(default_factory=list)  # [ad, eski, yeni]
    error: str = ""
    snapshot: str = ""
    held: list[str] = field(default_factory=list)  # uygulama seçimi gereği bekletilenler


def load_state(path: Path = STATE_FILE) -> AutoUpdateState:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return AutoUpdateState()
    if not isinstance(data, dict):
        return AutoUpdateState()
    known = AutoUpdateState.__dataclass_fields__
    return AutoUpdateState(**{k: v for k, v in data.items() if k in known})


def _save_state(state: AutoUpdateState) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(STATE_DIR, 0o755)
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(asdict(state), ensure_ascii=False, indent=2), encoding="utf-8")
    os.chmod(tmp, 0o644)
    tmp.replace(STATE_FILE)


# --- Çalıştırma (root) ---


def _run(
    cmd: list[str],
    timeout: int = 3600,
    user: pwd.struct_passwd | None = None,
    full: bool = False,
) -> tuple[bool, str]:
    """full=False: çıktının son 3000 karakteri (hata metni); True: ayrıştırma için tamamı."""
    env = {**os.environ, **_APT_ENV}
    ids: dict = {}
    if user:  # kullanıcının kimliğiyle çalışır; root'un ortamı ona geçmez
        env = {
            "PATH": os.environ.get("PATH", os.defpath),
            "HOME": user.pw_dir,
            "USER": user.pw_name,
            "LANG": "C.UTF-8",
        }
        ids = {
            "user": user.pw_uid,
            "group": user.pw_gid,
            "extra_groups": os.getgrouplist(user.pw_name, user.pw_gid),
        }
    try:
        r = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            shell=False,
            env=env,
            **ids,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, str(exc)
    out = r.stdout + r.stderr
    return r.returncode == 0, out if full else out[-3000:]


def parse_timeshift_list(out: str) -> list[tuple[str, str]]:
    """`timeshift --list` → [(anlık görüntü adı, açıklama)] (eskiden yeniye)."""
    result = []
    for line in out.splitlines():
        m = re.match(r"^\s*\d+\s+>\s+(\S+)\s+(?:[A-Z]+\s+)?(.*)$", line)
        if m:
            result.append((m.group(1), m.group(2).strip()))
    return result


def _snapshot() -> str:
    ok, _ = _run(["timeshift", "--create", "--comments", SNAPSHOT_COMMENT], timeout=7200)
    if not ok:
        return ""
    _, out = _run(["timeshift", "--list"], timeout=120)
    ours = [name for name, desc in parse_timeshift_list(out) if desc == SNAPSHOT_COMMENT]
    for old in ours[:-SNAPSHOTS_TO_KEEP]:
        _run(["timeshift", "--delete", "--snapshot", old], timeout=1800)
    return ours[-1] if ours else ""


def _chosen(cfg: AutoUpdateConfig, kind: str) -> set[str]:
    prefix = kind + ":"
    return {a[len(prefix) :] for a in cfg.apps if a.startswith(prefix)}


def parse_apt_depends(out: str) -> set[str]:
    """`apt-cache depends --recurse` çıktısındaki paket adları (girintisiz satırlar; uyarı ve
    <sanal paket> satırları ada benzemediği için atlanır)."""
    return {line for line in out.splitlines() if _PKG_NAME.fullmatch(line)}


def apt_held(cfg: AutoUpdateConfig, pending: list, app_packages: set[str], deps: set[str]) -> list:
    """Bu çalıştırmada bekletilecek APT paketleri.

    except: seçilen uygulamalar bekler. only: seçilenler ve bağımlılıkları dışındakiler bekler;
    always_security açıkken yalnızca menüde programı olan, güvenlik dışı paketler bekler (sistem
    bileşenleri ve güvenlik güncellemeleri her zaman kurulur).
    """
    chosen = _chosen(cfg, "apt")
    if cfg.selection == "except":
        return [p for p in pending if p.name in chosen]
    if cfg.selection != "only":
        return []
    keep = chosen | deps
    if cfg.always_security:
        return [
            p
            for p in pending
            if p.name not in keep and p.name in app_packages and not p.is_security
        ]
    return [p for p in pending if p.name not in keep]


def kernel_held(pending: list) -> list:
    """Çekirdek güncellemeleri (yamalar dahil) yalnızca kullanıcı onayıyla kurulur."""
    from linwas.backend.packages import is_kernel_package

    return [p for p in pending if is_kernel_package(p.name)]


def hold_file(held: list, path: Path) -> list[str]:
    """Bekletme dosyasını yazar; apt-get'e verilecek seçenekleri döner (boşsa dosya yok)."""
    if not held:
        return []
    path.parent.mkdir(parents=True, exist_ok=True)
    # Varsa /etc/apt/preferences içeriği korunur; preferences.d zaten okunur
    path.write_text(pin_text(held, _read(APT_PREFERENCES)), encoding="utf-8")
    return ["-o", f"Dir::Etc::Preferences={path}"]


def pin_text(held: list, base: str = "") -> str:
    """apt_preferences(5): bekletilen paketi kurulu sürümünde tutar (1001 = aday odur)."""
    blocks = [base.strip()] if base.strip() else []
    for name, version in sorted({(p.name, p.installed_version) for p in held}):
        blocks.append(f"Package: {name}\nPin: version {version}\nPin-Priority: 1001")
    return "\n\n".join(blocks) + "\n"


def _apt_held_for(cfg: AutoUpdateConfig, pending: list) -> list:
    if cfg.selection == "all":
        return []
    from linwas.backend.installed_apps import apt_app_packages

    chosen = _chosen(cfg, "apt")
    deps: set[str] = set()
    if cfg.selection == "only" and chosen:
        # Seçilen uygulamanın yeni sürümü yeni kütüphane isterse onlar bekletilmesin
        cmd = ["apt-cache", "depends", "--recurse", "--no-recommends", "--no-suggests"]
        cmd += ["--no-conflicts", "--no-breaks", "--no-replaces", "--no-enhances", *sorted(chosen)]
        deps = parse_apt_depends(_run(cmd, timeout=300, full=True)[1])
    apps = apt_app_packages() if cfg.selection == "only" else set()
    return apt_held(cfg, pending, apps, deps)


def _upgrade_apt(cfg: AutoUpdateConfig, state: AutoUpdateState) -> bool:
    from linwas.backend.packages import list_upgradable

    ok, out = _run(["apt-get", "-q", *_APT_OPTS, "update"])
    if not ok:
        state.error = out
        return False
    pending = list_upgradable()
    held = _apt_held_for(cfg, pending) + kernel_held(pending)
    held_names = {p.name for p in held}
    state.held += sorted(held_names)
    if not {p.name for p in pending} - held_names:
        return True
    if cfg.snapshot and shutil.which("timeshift"):
        state.snapshot = _snapshot()
    limit = []
    if cfg.dl_limit_kb:  # apt.conf: Acquire::<yöntem>::Dl-Limit, KB/sn
        limit = ["-o", f"Acquire::http::Dl-Limit={cfg.dl_limit_kb}"]
        limit += ["-o", f"Acquire::https::Dl-Limit={cfg.dl_limit_kb}"]
    # Yalnızca bu çalıştırmaya özel: preferences.d ve elle güncelleme etkilenmez
    limit += hold_file(held, PIN_FILE)
    try:
        # --with-new-pkgs: yeni bağımlılık isteyen güncellemeler; paket kaldırmaz. Çekirdek üst
        # paketi bekletildiği için yeni çekirdek kurulmaz
        ok, out = _run(["apt-get", "-q", "-y", *_APT_OPTS, *limit, "upgrade", "--with-new-pkgs"])
    finally:
        PIN_FILE.unlink(missing_ok=True)
    still = {p.name for p in list_upgradable()}
    state.packages = [
        [p.name, p.installed_version, p.available_version] for p in pending if p.name not in still
    ]
    if not ok:
        state.error = out
    return ok


def parse_flatpak_refs(out: str) -> list[str]:
    """`flatpak remote-ls --updates --columns=ref` → ref'ler (uyarı satırları atlanır)."""
    return [line.strip() for line in out.splitlines() if _FLATPAK_REF.fullmatch(line.strip())]


def flatpak_targets(cfg: AutoUpdateConfig, refs: list[str]) -> tuple[list[str], list[str]]:
    """(güncellenecek ref'ler, bekletilen kimlikler). Tam ref verilir: aynı kimliğin birden çok
    dalı kuruluyken flatpak soru sormasın. Çalışma ortamları sistem bileşeni sayılır."""
    if cfg.selection == "all":
        return refs, []
    chosen = _chosen(cfg, "flatpak")
    targets: list[str] = []
    held: list[str] = []
    for ref in refs:
        kind, app_id = ref.split("/")[:2]
        if kind == "runtime":
            keep = cfg.selection == "except" or cfg.always_security
        elif cfg.selection == "except":
            keep = app_id not in chosen
        else:
            keep = app_id in chosen
        if keep:
            targets.append(ref)
        else:
            held.append(app_id)
    return targets, held


def _upgrade_flatpaks(cfg: AutoUpdateConfig, state: AutoUpdateState) -> bool:
    """Sistem kurulumunu root, kullanıcı kurulumlarını sahibinin kimliğiyle günceller."""
    if not shutil.which("flatpak"):
        return True
    users = [
        u
        for u in pwd.getpwall()
        if u.pw_uid >= 1000 and os.path.isdir(os.path.join(u.pw_dir, ".local/share/flatpak/app"))
    ]
    scopes: list[tuple[str, pwd.struct_passwd | None]] = [("--system", None)]
    scopes += [("--user", u) for u in users]
    all_ok = True
    for scope, user in scopes:
        ls = ["flatpak", "remote-ls", scope, "--updates", "--columns=ref"]
        ok, out = _run(ls, timeout=300, user=user, full=True)
        targets, held = flatpak_targets(cfg, parse_flatpak_refs(out) if ok else [])
        state.held += held
        if targets:
            # "all" kipinde ref verilmez (eskisi gibi her şey); seçimde yalnızca hedefler
            refs = [] if cfg.selection == "all" else targets
            # shortcut: Dl-Limit yalnızca apt'ye uygulanır, flatpak'te indirme sınırı seçeneği yok
            ok, out = _run(["flatpak", "update", scope, "-y", "--noninteractive", *refs], user=user)
            state.packages += [[ref.split("/")[1], "", ""] for ref in targets]
        if not ok:
            state.error = f"{state.error}\n{out}".strip()
            all_ok = False
    return all_ok


def run_once(now: datetime | None = None) -> AutoUpdateState:
    now = now or datetime.now(timezone.utc)
    state = AutoUpdateState(last_run=now.isoformat(timespec="seconds"))
    cfg = load_config()
    skip = ""
    if not cfg.enabled:
        skip = "disabled"
    elif paused_until(cfg, now):
        skip = "paused"
    elif on_battery():
        skip = "battery"
    elif is_metered():
        skip = "metered"
    if skip:
        state.result, state.reason = "skipped", skip
        return state

    # APT hatası Flatpak güncellemesini engellemesin
    apt_ok = _upgrade_apt(cfg, state)
    flatpak_ok = _upgrade_flatpaks(cfg, state)
    if apt_ok and flatpak_ok:
        state.result = "updated" if state.packages else "up_to_date"
    else:
        state.result = "failed"
    return state


def main() -> int:
    if os.geteuid() != 0:
        print("linwas-autoupdate: root olarak çalışmalı", file=sys.stderr)
        return 2
    with open(LOCK_FILE, "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return 0  # başka bir çalıştırma sürüyor
        state = run_once()
        _save_state(state)
    print(f"linwas-autoupdate: {state.result} {state.reason}".strip())
    return 1 if state.result == "failed" else 0


if __name__ == "__main__":
    sys.exit(main())
