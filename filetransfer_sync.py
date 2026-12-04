#!/usr/bin/env python3
"""
HomeOS Sync — transfert automatique RPi3 -> NAS Synology DS420+.

Principe (spooler idempotent, crash-safe, compte NON-admin) :
  - chaque "job" mappe un dossier local vers un chemin distant sur le NAS
    (style Synology : /NomDuPartage/sous/dossier) ;
  - un fichier n'est transféré que s'il est "stable" (mtime inchangé depuis
    STABILITY_SECONDS) et sans extension temporaire ;
  - après upload réussi : déplacement vers .homeos_sent/ (ou suppression) ;
  - en cas d'échec : on ne touche à rien -> retry au scan suivant.

Deux modes par job :
  - "spool" (défaut) : comportement ci-dessus, transfert unique.
  - "backup"         : copie régulière toutes les `interval` secondes, la
    source n'est jamais déplacée ni supprimée ; fichier non renvoyé s'il n'a
    pas changé. Les bases SQLite sont copiées via un snapshot cohérent (API
    backup), même si elles sont en cours d'écriture. En mode backup, `local`
    peut aussi désigner un fichier unique (ex : une base SQLite).

Deux transports interchangeables, tous deux compatibles compte non-admin :
  - SmbTransport         : pur Python (smbprotocol), pas de montage, pas de root.
  - FileStationTransport : API DSM SYNO.FileStation.Upload (pur requests).

Usage :
  python filetransfer_sync.py            # boucle (un scan toutes les SCAN_INTERVAL s)
  python filetransfer_sync.py --once     # un seul scan (pour cron / systemd timer)
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import sqlite3
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

# --- Config (depuis config.py, gitignored ; voir config.example.py) ----------
# config.py est lu localement ou monté par Docker en /app/config.py.
# S'il est absent, les variables d'environnement NAS_HOST, NAS_USER, NAS_PASS
# et SYNC_JOBS (JSON) prennent le relais.
# Dans tous les cas, la variable d'environnement NAS_PASS, si elle est définie,
# a priorité sur la valeur de config.py (mot de passe hors du fichier en prod).
try:
    import config  # type: ignore
except ImportError:
    import types as _types
    _required = [v for v in ("NAS_HOST", "NAS_USER", "NAS_PASS", "SYNC_JOBS")
                 if not os.environ.get(v)]
    if _required:
        print(f"ERREUR : config.py introuvable, "
              f"variables manquantes : {_required}\n"
              "Copie config.example.py -> config.py ou définis les variables d'env.",
              file=sys.stderr)
        sys.exit(1)
    config = _types.SimpleNamespace(  # type: ignore[assignment]
        NAS_HOST=os.environ["NAS_HOST"],
        NAS_USER=os.environ["NAS_USER"],
        NAS_PASS=os.environ["NAS_PASS"],
        TRANSPORT=os.environ.get("TRANSPORT", "smb"),
        NAS_PORT=int(os.environ.get("NAS_PORT", "5000")),
        NAS_HTTPS=os.environ.get("NAS_HTTPS", "false").lower() == "true",
        STABILITY_SECONDS=int(os.environ.get("STABILITY_SECONDS", "15")),
        SCAN_INTERVAL=int(os.environ.get("SCAN_INTERVAL", "30")),
        SYNC_JOBS=json.loads(os.environ["SYNC_JOBS"]),
    )

if os.environ.get("NAS_PASS"):
    config.NAS_PASS = os.environ["NAS_PASS"]
elif not getattr(config, "NAS_PASS", None):
    print("ERREUR : mot de passe NAS absent. Définis la variable d'environnement "
          "NAS_PASS (recommandé) ou NAS_PASS dans config.py.", file=sys.stderr)
    sys.exit(1)

SENT_DIRNAME = ".homeos_sent"
log = logging.getLogger("homeos_sync")


# --- Définition d'un job de synchro ------------------------------------------
MODE_SPOOL = "spool"     # transfert unique puis déplacement/suppression locale
MODE_BACKUP = "backup"   # copie régulière, la source n'est jamais touchée


@dataclass
class SyncJob:
    name: str
    local: Path
    remote: str                       # ex: "/music" ou "/data/sensors"
    ignore_ext: tuple[str, ...] = (".part", ".tmp", ".crdownload", ".partial")
    delete_after: bool = False        # False => déplacer vers .homeos_sent/
    mode: str = MODE_SPOOL
    interval: float | None = None     # backup : période en secondes
    # État d'exécution (non configurable)
    next_due: float = field(default=0.0, init=False)
    last_sig: dict[Path, tuple] = field(default_factory=dict, init=False)

    @classmethod
    def from_dict(cls, d: dict) -> "SyncJob":
        mode = d.get("mode", MODE_SPOOL)
        if mode not in (MODE_SPOOL, MODE_BACKUP):
            raise ValueError(f"[{d['name']}] mode inconnu : {mode!r} "
                             f"({MODE_SPOOL} | {MODE_BACKUP})")
        interval = d.get("interval")
        if mode == MODE_BACKUP:
            if not interval or float(interval) <= 0:
                raise ValueError(f"[{d['name']}] mode backup : 'interval' "
                                 "(secondes, > 0) obligatoire")
            if d.get("delete_after"):
                raise ValueError(f"[{d['name']}] mode backup : 'delete_after' "
                                 "interdit (la source n'est jamais supprimée)")
        return cls(
            name=d["name"],
            local=Path(d["local"]).expanduser(),
            remote=d["remote"],
            ignore_ext=tuple(e.lower() for e in d.get("ignore_ext",
                             (".part", ".tmp", ".crdownload", ".partial"))),
            delete_after=bool(d.get("delete_after", False)),
            mode=mode,
            interval=float(interval) if interval else None,
        )


# --- Interface transport ------------------------------------------------------
class Transport(Protocol):
    def connect(self) -> None: ...
    def upload(self, local_file: Path, remote_dir: str) -> None: ...
    def close(self) -> None: ...


# --- Transport 1 : SMB pur Python (smbprotocol) ------------------------------
class SmbTransport:
    """Transfert via SMB sans montage ni root. Le compte non-admin doit avoir
    les droits lecture/écriture sur le dossier partagé visé."""

    def __init__(self, host: str, user: str, password: str):
        self.host = host
        self.user = user
        self.password = password
        self._connected = False

    def connect(self) -> None:
        import smbclient  # import paresseux : dépendance optionnelle
        smbclient.register_session(self.host, username=self.user,
                                   password=self.password)
        self._connected = True
        log.info("Session SMB ouverte vers %s", self.host)

    def _unc(self, remote_path: str) -> str:
        # "/music/albums" -> r"\\host\music\albums"
        parts = [p for p in remote_path.strip("/").split("/") if p]
        return "\\\\" + "\\".join([self.host, *parts])

    def upload(self, local_file: Path, remote_dir: str) -> None:
        import smbclient
        import smbclient.shutil as smb_shutil
        remote_dir_unc = self._unc(remote_dir)
        smbclient.makedirs(remote_dir_unc, exist_ok=True)
        remote_file_unc = remote_dir_unc + "\\" + local_file.name
        # Écriture atomique : upload vers "<nom>.part" puis renommage côté
        # serveur (rename atomique). Le fichier final n'est donc jamais
        # visible à moitié écrit, et une éventuelle version existante n'est
        # remplacée qu'une fois la nouvelle entièrement transférée.
        remote_part_unc = remote_file_unc + ".part"
        try:
            smb_shutil.copyfile(str(local_file), remote_part_unc)
            smbclient.replace(remote_part_unc, remote_file_unc)
        except Exception:
            try:
                smbclient.remove(remote_part_unc)
            except Exception:                          # noqa: BLE001
                pass    # .part orphelin : il sera écrasé au prochain essai
            raise

    def close(self) -> None:
        if self._connected:
            import smbclient
            smbclient.reset_connection_cache()
            self._connected = False


# --- Transport 2 : API FileStation (DSM REST) --------------------------------
class FileStationTransport:
    """Transfert via SYNO.FileStation.Upload. Réutilise le pattern d'auth
    non-admin déjà en place dans HomeOS (session 'FileStation')."""

    def __init__(self, host: str, user: str, password: str,
                 port: int = 5000, https: bool = False):
        scheme = "https" if https else "http"
        self.base = f"{scheme}://{host}:{port}/webapi"
        self.user = user
        self.password = password
        self._sid: str | None = None
        self._session = None

    def connect(self) -> None:
        import requests
        self._session = requests.Session()
        r = self._session.get(f"{self.base}/auth.cgi", params={
            "api": "SYNO.API.Auth", "version": "6", "method": "login",
            "account": self.user, "passwd": self.password,
            "session": "FileStation", "format": "sid",
        }, timeout=15)
        data = r.json()
        if not data.get("success"):
            raise RuntimeError(f"Auth FileStation échouée : {data}")
        self._sid = data["data"]["sid"]
        log.info("Session FileStation ouverte vers %s", self.base)

    def upload(self, local_file: Path, remote_dir: str) -> None:
        # Le champ "file" DOIT être envoyé en dernier dans le multipart.
        form = {
            "api": "SYNO.FileStation.Upload", "version": "2", "method": "upload",
            "path": remote_dir, "create_parents": "true", "overwrite": "true",
            "_sid": self._sid,
        }
        with open(local_file, "rb") as fh:
            files = {"file": (local_file.name, fh, "application/octet-stream")}
            r = self._session.post(f"{self.base}/entry.cgi", data=form,
                                   files=files, timeout=300)
        data = r.json()
        if not data.get("success"):
            raise RuntimeError(f"Upload échoué ({local_file.name}) : {data}")

    def close(self) -> None:
        if self._sid and self._session:
            try:
                self._session.get(f"{self.base}/auth.cgi", params={
                    "api": "SYNO.API.Auth", "version": "6", "method": "logout",
                    "session": "FileStation",
                }, timeout=10)
            except Exception:
                pass
            finally:
                self._sid = None
                self._session = None


# --- Cœur du spooler ----------------------------------------------------------
def _is_stable(path: Path, min_age: float) -> bool:
    """Un fichier est prêt si son mtime n'a pas bougé depuis min_age secondes."""
    try:
        return (time.time() - path.stat().st_mtime) >= min_age
    except OSError:
        return False


def _remote_dir_for(job: SyncJob, rel: Path) -> str:
    sub = rel.parent.as_posix()
    if sub in ("", "."):
        return job.remote
    return job.remote.rstrip("/") + "/" + sub


SQLITE_MAGIC = b"SQLite format 3\x00"
SQLITE_SIDECARS = ("-wal", "-shm", "-journal")


def _is_sqlite(path: Path) -> bool:
    try:
        with open(path, "rb") as fh:
            return fh.read(len(SQLITE_MAGIC)) == SQLITE_MAGIC
    except OSError:
        return False


def _signature(path: Path) -> tuple:
    """Empreinte (mtime, taille) du fichier et de son éventuel -wal SQLite :
    en mode WAL, les écritures vont dans le -wal tant qu'il n'y a pas de
    checkpoint, le fichier principal peut donc rester inchangé."""
    sig = []
    for p in (path, path.with_name(path.name + "-wal")):
        try:
            st = p.stat()
            sig.append((st.st_mtime_ns, st.st_size))
        except FileNotFoundError:
            sig.append(None)
    return tuple(sig)


def _sqlite_snapshot(src: Path, dst: Path) -> None:
    """Copie cohérente d'une base SQLite en cours d'utilisation (API backup :
    inclut le contenu du -wal, sans bloquer l'écrivain)."""
    src_cx = sqlite3.connect(f"{src.resolve().as_uri()}?mode=ro", uri=True,
                             timeout=30)
    try:
        dst_cx = sqlite3.connect(str(dst))
        try:
            src_cx.backup(dst_cx)
        finally:
            dst_cx.close()
    finally:
        src_cx.close()


def _candidates(job: SyncJob, stability: float):
    """Fichiers du job à traiter, avec leur chemin relatif (relatif au dossier
    local, ou simple nom de fichier si `local` désigne un fichier unique)."""
    if job.local.is_file():
        paths, base = [job.local], job.local.parent
    else:
        paths, base = job.local.rglob("*"), job.local
    for path in paths:
        if not path.is_file():
            continue
        if SENT_DIRNAME in path.parts:
            continue
        if path.suffix.lower() in job.ignore_ext:
            continue
        if job.mode == MODE_BACKUP and path.name.endswith(SQLITE_SIDECARS):
            continue          # inclus dans le snapshot de la base principale
        if any(path.parent.glob("*.lock")):
            log.debug("[%s] ignoré (lock présent) : %s", job.name, path.name)
            continue
        # Une base SQLite en backup est copiée via un snapshot cohérent : pas
        # besoin d'attendre qu'elle soit stable (elle ne le serait jamais).
        if not (job.mode == MODE_BACKUP and _is_sqlite(path)) \
                and not _is_stable(path, stability):
            continue
        yield path, path.relative_to(base)


def _spool_file(job: SyncJob, transport: Transport, path: Path, rel: Path,
                remote_dir: str) -> None:
    transport.upload(path, remote_dir)
    # succès : on libère le fichier localement
    if job.delete_after:
        path.unlink(missing_ok=True)
    else:
        dest = job.local / SENT_DIRNAME / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(path), str(dest))


def _backup_file(job: SyncJob, transport: Transport, path: Path,
                 remote_dir: str) -> bool:
    """Envoie une copie de path ; renvoie False si inchangé depuis le dernier
    envoi réussi. La source n'est jamais modifiée."""
    sig = _signature(path)
    if job.last_sig.get(path) == sig:
        return False
    if _is_sqlite(path):
        with tempfile.TemporaryDirectory(prefix="homeos_snap_") as tmp:
            snap = Path(tmp) / path.name
            _sqlite_snapshot(path, snap)
            transport.upload(snap, remote_dir)
    else:
        transport.upload(path, remote_dir)
    job.last_sig[path] = sig
    return True


def _scan_job(job: SyncJob, transport: Transport,
              stability: float) -> tuple[int, int]:
    """Renvoie (fichiers transférés, échecs)."""
    if job.local.is_file():
        # Fichier unique : uniquement en backup (en spool, le fichier serait
        # déplacé après envoi et le job n'aurait plus rien à surveiller).
        if job.mode != MODE_BACKUP:
            log.warning("[%s] mode spool : 'local' doit être un dossier, "
                        "pas un fichier : %s", job.name, job.local)
            return 0, 0
    elif not job.local.is_dir():
        log.warning("[%s] chemin local introuvable : %s", job.name, job.local)
        return 0, 0

    transferred = failed = 0
    for path, rel in _candidates(job, stability):
        remote_dir = _remote_dir_for(job, rel)
        try:
            if job.mode == MODE_BACKUP:
                if not _backup_file(job, transport, path, remote_dir):
                    log.debug("[%s] inchangé : %s", job.name, rel)
                    continue
            else:
                _spool_file(job, transport, path, rel, remote_dir)
        except Exception as exc:                       # noqa: BLE001
            log.error("[%s] échec %s -> %s : %s", job.name, rel, remote_dir, exc)
            failed += 1
            continue                                   # on retentera plus tard

        transferred += 1
        log.info("[%s] OK : %s -> %s/", job.name, rel, remote_dir)

    return transferred, failed


def run_once(jobs: list[SyncJob], transport: Transport, stability: float,
             retry_delay: float | None = None) -> int:
    """Traite les jobs donnés. Si retry_delay est fourni, replanifie chaque
    job : période normale si tout a réussi, retry_delay sinon."""
    transport.connect()
    total = 0
    try:
        for job in jobs:
            start = time.monotonic()
            n, failed = _scan_job(job, transport, stability)
            total += n
            if retry_delay is not None:
                period = job.interval if job.mode == MODE_BACKUP else retry_delay
                job.next_due = start + (retry_delay if failed else period)
        return total
    finally:
        transport.close()


def build_transport() -> Transport:
    kind = getattr(config, "TRANSPORT", "smb").lower()
    if kind == "smb":
        return SmbTransport(config.NAS_HOST, config.NAS_USER, config.NAS_PASS)
    if kind == "filestation":
        return FileStationTransport(
            config.NAS_HOST, config.NAS_USER, config.NAS_PASS,
            port=getattr(config, "NAS_PORT", 5000),
            https=getattr(config, "NAS_HTTPS", False),
        )
    raise ValueError(f"TRANSPORT inconnu : {kind!r} (smb | filestation)")


def main() -> None:
    parser = argparse.ArgumentParser(description="HomeOS Sync RPi -> NAS")
    parser.add_argument("--once", action="store_true",
                        help="un seul scan puis sortie (cron / systemd timer)")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    jobs = [SyncJob.from_dict(d) for d in config.SYNC_JOBS]
    stability = getattr(config, "STABILITY_SECONDS", 15)
    interval = getattr(config, "SCAN_INTERVAL", 30)

    if args.once:
        n = run_once(jobs, build_transport(), stability)
        log.info("Scan terminé : %d fichier(s) transféré(s).", n)
        return

    log.info("Démarrage du spooler (scan toutes les %ds).", interval)
    for job in jobs:
        if job.mode == MODE_BACKUP:
            log.info("[%s] sauvegarde toutes les %gs.", job.name, job.interval)
    while True:
        now = time.monotonic()
        due = [j for j in jobs if j.next_due <= now]
        if due:
            try:
                run_once(due, build_transport(), stability, retry_delay=interval)
            except Exception as exc:                   # noqa: BLE001
                log.error("Scan en échec (NAS injoignable ?) : %s", exc)
                for job in due:                        # on retentera plus tard
                    job.next_due = now + interval
        wait = min(j.next_due for j in jobs) - time.monotonic()
        time.sleep(max(1.0, wait))


if __name__ == "__main__":
    main()
