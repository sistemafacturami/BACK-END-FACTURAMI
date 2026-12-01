"""
FACTURAMI - Respaldo Automático Seguro en Caliente de SQLite (WAL-safe).
========================================================================
Usa la API nativa sqlite3.Connection.backup() para copiar la base de datos
sin corrupción incluso mientras Gunicorn está atendiendo escrituras en WAL mode.

Características:
  - Verifica integridad del respaldo con PRAGMA integrity_check.
  - Comprime el archivo resultante en .db.gz para ahorrar disco.
  - Rotación automática conservando los últimos N respaldos (default: 14).

Uso:
  python3 scripts/backup_db.py [--db /app/facturami.db] [--backup-dir /app/backups] [--keep 14]
"""
import argparse
import gzip
import os
import shutil
import sqlite3
import sys
from datetime import datetime, timezone, timedelta


def create_sqlite_backup(db_path: str, backup_dir: str, keep: int = 14) -> dict:
    db_abs = os.path.abspath(db_path)
    if not os.path.exists(db_abs):
        raise FileNotFoundError(f"Base de datos no encontrada: {db_abs}")

    os.makedirs(backup_dir, exist_ok=True)
    cr_tz = timezone(timedelta(hours=-6))
    ts = datetime.now(cr_tz).strftime('%Y%m%d_%H%M%S')
    raw_dest = os.path.join(backup_dir, f"facturami_{ts}.db")
    gz_dest = raw_dest + ".gz"

    # 1. Copia atómica en caliente mediante SQLite Online Backup API
    src = sqlite3.connect(db_abs, timeout=30)
    dst = sqlite3.connect(raw_dest)
    try:
        src.backup(dst)
        # 2. Verificar integridad del respaldo antes de comprimir
        check = dst.execute("PRAGMA integrity_check").fetchone()
        if not check or str(check[0]).lower() != 'ok':
            raise RuntimeError(f"Fallo integrity_check en respaldo: {check}")
    finally:
        dst.close()
        src.close()

    # 3. Comprimir con gzip y eliminar el .db temporal sin comprimir
    try:
        with open(raw_dest, 'rb') as f_in, gzip.open(gz_dest, 'wb', compresslevel=6) as f_out:
            shutil.copyfileobj(f_in, f_out)
    finally:
        if os.path.exists(raw_dest):
            os.remove(raw_dest)

    size_bytes = os.path.getsize(gz_dest)

    # 4. Rotación: conservar solo los `keep` respaldos más recientes
    deleted = []
    if keep > 0:
        backups = sorted(
            [
                os.path.join(backup_dir, f)
                for f in os.listdir(backup_dir)
                if f.startswith("facturami_") and f.endswith(".db.gz")
            ],
            reverse=True,
        )
        for old_path in backups[keep:]:
            try:
                os.remove(old_path)
                deleted.append(os.path.basename(old_path))
            except OSError:
                pass

    return {
        'ok': True,
        'file': gz_dest,
        'size_bytes': size_bytes,
        'deleted_old': deleted,
    }


def main():
    base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    default_db = os.environ.get('FACTURAMI_DB_PATH', os.path.join(base_dir, 'facturami.db'))
    default_dir = os.environ.get('FACTURAMI_BACKUP_DIR', os.path.join(base_dir, 'backups'))

    parser = argparse.ArgumentParser(description='Respaldo seguro en caliente de facturami.db')
    parser.add_argument('--db', default=default_db, help='Ruta de facturami.db')
    parser.add_argument('--backup-dir', default=default_dir, help='Carpeta destino de respaldos')
    parser.add_argument('--keep', type=int, default=14, help='Cantidad máxima de respaldos a conservar')
    args = parser.parse_args()

    try:
        res = create_sqlite_backup(args.db, args.backup_dir, keep=args.keep)
        print(
            f"[BACKUP OK] {res['file']} ({res['size_bytes']:,} bytes)"
            + (f" | Rotados: {len(res['deleted_old'])}" if res['deleted_old'] else "")
        )
    except Exception as e:
        print(f"[BACKUP ERROR] {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == '__main__':
    main()
