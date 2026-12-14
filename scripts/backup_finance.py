#!/usr/bin/env python3
"""Sauvegarde atomique de la base SQLite (.backup()) et des justificatifs privés avec empreinte SHA-256.

Usage manuel :
    ./.venv/bin/python scripts/backup_finance.py --out /var/backups/anemrabat

Exemple de tâche cron quotidienne (tous les jours à 03h15, dossier hors dépôt Git) :
    15 3 * * * /srv/anemrabat/.venv/bin/python /srv/anemrabat/scripts/backup_finance.py --out /var/backups/anemrabat --keep-days 30 >> /var/log/anemrabat-backup.log 2>&1

Contenu généré dans --out :
    - anemrabat-YYYYMMDD-HHMMSS.db              (snapshot SQLite cohérent WAL-safe)
    - finance_receipts-YYYYMMDD-HHMMSS.tar.gz   (archive des justificatifs privés)
    - backup-YYYYMMDD-HHMMSS.sha256             (empreintes SHA-256 vérifiables par `sha256sum -c`)
"""

from __future__ import annotations

import argparse
import hashlib
import os
import sqlite3
import sys
import tarfile
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import config


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def run_backup(out_dir: Path, keep_days: int = 0) -> Path:
    db_path = Path(config.DATABASE_PATH)
    receipts_dir = Path(config.FINANCE_RECEIPTS_DIR)

    if not db_path.is_file():
        raise FileNotFoundError(f"Base SQLite introuvable : {db_path}")

    out_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(out_dir, 0o700)
    except OSError:
        pass

    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%SZ")
    db_backup_path = out_dir / f"anemrabat-{stamp}.db"
    receipts_tar_path = out_dir / f"finance_receipts-{stamp}.tar.gz"
    sha_manifest_path = out_dir / f"backup-{stamp}.sha256"

    # 1. Copie cohérente WAL-safe via l'API officielle SQLite .backup()
    src = sqlite3.connect(str(db_path), timeout=30.0)
    dst = sqlite3.connect(str(db_backup_path))
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()

    try:
        os.chmod(db_backup_path, 0o600)
    except OSError:
        pass

    # 2. Archive des justificatifs privés (même si le dossier est encore vide)
    with tarfile.open(receipts_tar_path, "w:gz") as tar:
        if receipts_dir.is_dir():
            tar.add(receipts_dir, arcname="finance_receipts")

    try:
        os.chmod(receipts_tar_path, 0o600)
    except OSError:
        pass

    # 3. Fichier manifeste SHA-256 horodaté (compatible `sha256sum -c`)
    db_sha = _sha256_file(db_backup_path)
    tar_sha = _sha256_file(receipts_tar_path)
    manifest_text = (
        f"{db_sha}  {db_backup_path.name}\n"
        f"{tar_sha}  {receipts_tar_path.name}\n"
    )
    sha_manifest_path.write_text(manifest_text, encoding="utf-8")
    try:
        os.chmod(sha_manifest_path, 0o600)
    except OSError:
        pass

    # 4. Rétention optionnelle (supprime les anciennes archives > keep_days jours)
    if keep_days and keep_days > 0:
        cutoff = time.time() - (keep_days * 86400)
        for p in out_dir.iterdir():
            if not p.is_file():
                continue
            if p.name.startswith(("anemrabat-", "finance_receipts-", "backup-")) and p.stat().st_mtime < cutoff:
                p.unlink(missing_ok=True)

    return sha_manifest_path


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Sauvegarde SQLite (.backup()) + justificatifs privés + empreintes SHA-256."
    )
    parser.add_argument(
        "--out",
        required=True,
        help="Dossier de destination hors dépôt Git (ex: /var/backups/anemrabat).",
    )
    parser.add_argument(
        "--keep-days",
        type=int,
        default=0,
        help="Nombre de jours de conservation avant nettoyage automatique (0 = illimité).",
    )
    args = parser.parse_args()

    out_dir = Path(args.out).expanduser().resolve()
    manifest = run_backup(out_dir, keep_days=args.keep_days)
    print(f"Sauvegarde terminée : {manifest}")
    print(manifest.read_text(encoding="utf-8").strip())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
