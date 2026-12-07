#!/usr/bin/env python3
"""
Скрипт синхронизации статического сайта Hugo по FTP.
Зеркалирует каталог public/ на удаленный FTP-сервер с удалением устаревших файлов.
Использует встроенную библиотеку ftplib (без внешних зависимостей).

Решение о загрузке принимается по sha256-хешам из манифеста прошлого деплоя
(.deploy_manifest.json в корне репозитория), а не по размеру файла: Hugo
фингерпринтит ассеты (main.min.<64 hex>.css/.js), поэтому длина имени файла —
а значит и размер HTML-страниц — между сборками не меняется.
"""

import os
import sys
import json
import ftplib
import hashlib
import posixpath
import argparse
import tempfile
from pathlib import Path

MANIFEST_NAME = ".deploy_manifest.json"
CHUNK_SIZE = 1024 * 1024

# Расширения, которые нужно загружать раньше остальных: HTML ссылается на них.
PRIORITY_EXTS = (".css", ".js")


def load_config(config_path):
    config = {}
    if not os.path.exists(config_path):
        return config
    with open(config_path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if "=" in line:
                key, val = line.split("=", 1)
                config[key.strip()] = val.strip().strip('"').strip("'")
    return config


def sha256_file(path, chunk_size=CHUNK_SIZE):
    """Возвращает sha256-хеш файла в hex-виде."""
    digest = hashlib.sha256()
    with open(path, "rb") as fp:
        for chunk in iter(lambda: fp.read(chunk_size), b""):
            digest.update(chunk)
    return digest.hexdigest()


def load_manifest(manifest_path):
    """Читает манифест прошлого деплоя. Битый/отсутствующий манифест = пустой dict."""
    if not os.path.exists(manifest_path):
        return {}
    try:
        with open(manifest_path, "r", encoding="utf-8") as fp:
            data = json.load(fp)
    except (OSError, ValueError) as e:
        print(f"⚠️ Не удалось прочитать манифест {manifest_path}: {e}")
        print("   Все файлы будут загружены заново.")
        return {}
    if not isinstance(data, dict):
        print(
            f"⚠️ Манифест {manifest_path} имеет неожиданный формат, будет загружено всё."
        )
        return {}
    return {str(k): str(v) for k, v in data.items()}


def save_manifest(manifest_path, manifest):
    """Атомарно пишет манифест: temp-файл в том же каталоге + os.replace."""
    manifest_path = Path(manifest_path)
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(manifest_path.parent), prefix=manifest_path.name + ".", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fp:
            json.dump(manifest, fp, indent=2, sort_keys=True, ensure_ascii=False)
            fp.write("\n")
            fp.flush()
            os.fsync(fp.fileno())
        os.replace(tmp_name, manifest_path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _upload_sort_key(rel_path):
    """CSS/JS идут первыми, затем всё остальное; внутри группы — по алфавиту."""
    ext = posixpath.splitext(rel_path)[1].lower()
    return (0 if ext in PRIORITY_EXTS else 1, rel_path)


def build_upload_list(local_files, manifest, remote_files):
    """
    Чистая функция: что нужно загрузить.

    local_files: rel_path -> sha256 hex (локальные файлы)
    manifest:    rel_path -> sha256 hex (манифест прошлого успешного деплоя)
    remote_files: rel_path -> size (результат MLSD-сканирования)

    Файл грузится, если: его нет в манифесте, ИЛИ хеш отличается от манифеста,
    ИЛИ файла нет на сервере. Порядок: .css/.js первыми, дальше по алфавиту.
    """
    to_upload = []
    for rel_path, digest in local_files.items():
        if rel_path not in manifest:
            to_upload.append(rel_path)
        elif manifest[rel_path] != digest:
            to_upload.append(rel_path)
        elif rel_path not in remote_files:
            to_upload.append(rel_path)
    return sorted(to_upload, key=_upload_sort_key)


class FTPSync:
    def __init__(
        self,
        host,
        port,
        user,
        passwd,
        remote_base_dir,
        local_base_dir,
        dry_run=False,
        manifest_path=None,
    ):
        self.host = host
        self.port = int(port)
        self.user = user
        self.passwd = passwd
        self.remote_base = remote_base_dir.rstrip("/")
        self.local_base = Path(local_base_dir).resolve()
        self.dry_run = dry_run
        self.manifest_path = Path(
            manifest_path if manifest_path else self.local_base.parent / MANIFEST_NAME
        )
        self.ftp = None
        self.uploaded_count = 0
        self.deleted_count = 0
        self.failed_uploads = []
        self.failed_deletes = []

    def connect(self):
        if self.ftp:
            try:
                self.ftp.quit()
            except Exception:
                pass
        self.ftp = ftplib.FTP()
        self.ftp.connect(self.host, self.port, timeout=30)
        self.ftp.login(self.user, self.passwd)
        self.ftp.set_pasv(True)
        try:
            self.ftp.sendcmd("OPTS UTF8 ON")
        except Exception:
            pass

    def ensure_connection(self):
        try:
            self.ftp.voidcmd("NOOP")
        except Exception:
            print("🔄 Переподключение к FTP...")
            self.connect()

    def get_remote_tree(self):
        """Рекурсивно получает список всех удаленных файлов и папок через MLS."""
        remote_files = {}  # rel_path -> size
        remote_dirs = set()

        def scan_dir(r_dir, rel_prefix):
            self.ensure_connection()
            try:
                entries = list(self.ftp.mlsd(r_dir))
            except Exception as e:
                print(f"⚠️ Ошибка чтения директории {r_dir}: {e}")
                return

            for name, facts in entries:
                if name in (".", ".."):
                    continue
                f_type = facts.get("type")
                rel_p = posixpath.join(rel_prefix, name) if rel_prefix else name
                full_p = posixpath.join(r_dir, name)

                if f_type == "dir":
                    remote_dirs.add(rel_p)
                    scan_dir(full_p, rel_p)
                elif f_type == "file":
                    try:
                        sz = int(facts.get("size", -1))
                    except (ValueError, TypeError):
                        sz = -1
                    remote_files[rel_p] = sz

        base = self.remote_base if self.remote_base else "/"
        scan_dir(base, "")
        return remote_files, remote_dirs

    def ensure_remote_dir(self, remote_dir):
        if not remote_dir or remote_dir == "/":
            return
        parts = remote_dir.strip("/").split("/")
        current = ""
        for part in parts:
            current += "/" + part
            self.ensure_connection()
            try:
                self.ftp.cwd(current)
            except ftplib.error_perm:
                try:
                    self.ftp.mkd(current)
                except ftplib.error_perm:
                    pass

    def scan_local(self):
        """Локальные файлы и папки: rel_posix_path -> size / set()."""
        local_files = {}
        local_dirs = set()
        for root, dirs, files in os.walk(self.local_base):
            for d in dirs:
                rel_d = os.path.relpath(os.path.join(root, d), self.local_base).replace(
                    "\\", "/"
                )
                local_dirs.add(rel_d)
            for f in files:
                full_path = os.path.join(root, f)
                rel_f = os.path.relpath(full_path, self.local_base).replace("\\", "/")
                local_files[rel_f] = os.path.getsize(full_path)
        return local_files, local_dirs

    def upload_files(self, files_to_upload):
        """Загрузка новых/изменившихся файлов. Возвращает список неудачных путей."""
        base = self.remote_base if self.remote_base else ""
        for i, rel_f in enumerate(files_to_upload, 1):
            local_full_p = self.local_base / rel_f
            remote_full_p = posixpath.join(base, rel_f) if base else "/" + rel_f
            remote_parent_dir = posixpath.dirname(remote_full_p)

            self.ensure_remote_dir(remote_parent_dir)

            for attempt in range(3):
                try:
                    self.ensure_connection()
                    with open(local_full_p, "rb") as fp:
                        self.ftp.storbinary(f"STOR {remote_full_p}", fp)
                    self.uploaded_count += 1
                    if i % 20 == 0 or i == len(files_to_upload):
                        print(f"   Загружено: {i}/{len(files_to_upload)}...")
                    break
                except Exception as e:
                    if attempt == 2:
                        print(f"   ❌ Сбой при загрузке {rel_f}: {e}")
                        self.failed_uploads.append(rel_f)
                    else:
                        print(f"   ⚠️ Повторная попытка для {rel_f}...")
                        self.connect()
        return self.failed_uploads

    def delete_stale(self, files_to_delete, dirs_to_delete):
        """Удаление устаревших файлов и пустых папок. Возвращает список неудачных удалений."""
        if files_to_delete:
            print(f"🗑 Удаление устаревших файлов ({len(files_to_delete)} шт.)...")
            for rf in files_to_delete:
                full_r_path = (
                    posixpath.join(self.remote_base, rf)
                    if self.remote_base
                    else "/" + rf
                )
                self.ensure_connection()
                try:
                    self.ftp.delete(full_r_path)
                    self.deleted_count += 1
                except Exception as e:
                    print(f"   ⚠️ Ошибка при удалении {full_r_path}: {e}")
                    self.failed_deletes.append(rf)

        # Удаление устаревших пустых папок (в обратном порядке)
        for rd in dirs_to_delete:
            full_r_dir = (
                posixpath.join(self.remote_base, rd) if self.remote_base else "/" + rd
            )
            self.ensure_connection()
            try:
                self.ftp.rmd(full_r_dir)
            except Exception:
                # Папка может быть непустой — это не ошибка синхронизации.
                pass
        return self.failed_deletes

    def print_summary(self, files_to_delete):
        print("\n" + "=" * 45)
        print(f"🎉 Синхронизация {'(симуляция) ' if self.dry_run else ''}завершена!")
        print(f"   Загружено/обновлено: {self.uploaded_count} файлов")
        print(
            f"   Удалено устаревших:  {self.deleted_count if not self.dry_run else len(files_to_delete)} файлов"
        )
        print("=" * 45)

    def sync(self):
        """Возвращает 0 при успехе и 1, если синхронизация не завершилась полностью."""
        print(f"🔌 Подключение к FTP {self.host}:{self.port}...")
        self.connect()
        print(
            f"✅ Авторизация успешна! (Режим: {'DRY-RUN (симуляция)' if self.dry_run else 'БОЕВОЙ ДЕПЛОЙ'})"
        )

        # 1. Сканирование локальных файлов
        local_files, local_dirs = self.scan_local()
        print(f"📂 Локальных файлов для синхронизации: {len(local_files)}")

        # 2. Хеши локальных файлов + манифест прошлого деплоя
        print("🧮 Вычисление sha256 локальных файлов...")
        local_hashes = {
            rel_f: sha256_file(self.local_base / rel_f) for rel_f in local_files
        }
        manifest = load_manifest(self.manifest_path)
        print(
            f"📋 Записей в манифесте прошлого деплоя: {len(manifest)} ({self.manifest_path})"
        )

        # 3. Сканирование сервера
        print("🔍 Сканирование удаленного сервера...")
        remote_files, remote_dirs = self.get_remote_tree()
        print(
            f"📡 На сервере найдено файлов: {len(remote_files)}, папок: {len(remote_dirs)}"
        )

        # 4. План синхронизации (без изменений на сервере)
        files_to_upload = build_upload_list(local_hashes, manifest, remote_files)
        files_to_delete = [rf for rf in remote_files if rf not in local_files]
        dirs_to_delete = sorted(
            [rd for rd in remote_dirs if rd not in local_dirs], reverse=True
        )

        print(
            f"⬆️ Файлов к загрузке/обновлению: {len(files_to_upload)} из {len(local_files)}"
        )

        if self.dry_run:
            for rel_f in files_to_upload:
                print(f"   [DRY-RUN] Загрузка: {rel_f}")
                self.uploaded_count += 1
            if files_to_delete:
                print(f"🗑 Удаление устаревших файлов ({len(files_to_delete)} шт.)...")
                for rf in files_to_delete:
                    full_r_path = (
                        posixpath.join(self.remote_base, rf)
                        if self.remote_base
                        else "/" + rf
                    )
                    print(f"   [DRY-RUN] Удаление файла: {full_r_path}")
            for rd in dirs_to_delete:
                full_r_dir = (
                    posixpath.join(self.remote_base, rd)
                    if self.remote_base
                    else "/" + rd
                )
                print(f"   [DRY-RUN] Удаление директории: {full_r_dir}")
            try:
                self.ftp.quit()
            except Exception:
                pass
            self.print_summary(files_to_delete)
            return 0

        # 5. Сначала загрузка: новые ассеты должны появиться раньше HTML, который на них ссылается.
        self.upload_files(files_to_upload)

        # 6. И только потом удаление устаревшего.
        self.delete_stale(files_to_delete, dirs_to_delete)

        try:
            self.ftp.quit()
        except Exception:
            pass

        if self.failed_uploads or self.failed_deletes:
            print(
                f"❌ Синхронизация не завершена: ошибок загрузки {len(self.failed_uploads)}, "
                f"ошибок удаления {len(self.failed_deletes)}.",
                file=sys.stderr,
            )
            print(f"   Манифест {self.manifest_path} не изменён.", file=sys.stderr)
            self.print_summary(files_to_delete)
            return 1

        # 7. Манифест пишем только после полностью успешной синхронизации.
        save_manifest(self.manifest_path, local_hashes)
        print(
            f"📋 Манифест обновлён: {self.manifest_path} ({len(local_hashes)} записей)"
        )

        self.print_summary(files_to_delete)
        return 0


def main():
    parser = argparse.ArgumentParser(description="FTP Deployer for Hugo")
    parser.add_argument(
        "--dry-run", action="store_true", help="Симуляция без реальных изменений"
    )
    args = parser.parse_args()

    repo_root = Path(__file__).resolve().parents[4]
    config_file = repo_root / ".deploy_config"
    cfg = load_config(config_file)

    host = cfg.get("REMOTE_HOST", "")
    port = cfg.get("REMOTE_PORT", "21")
    user = cfg.get("REMOTE_USER", "")
    passwd = cfg.get("REMOTE_PASSWORD", "")
    remote_path = cfg.get("REMOTE_PATH", "")

    if not host or not user or not passwd:
        print(
            "❌ Ошибка: В .deploy_config должны быть указаны REMOTE_HOST, REMOTE_USER и REMOTE_PASSWORD!",
            file=sys.stderr,
        )
        sys.exit(1)

    local_dir = repo_root / "public"
    if not local_dir.is_dir():
        print(
            f"❌ Каталог {local_dir} не найден. Сначала запустите сборку Hugo!",
            file=sys.stderr,
        )
        sys.exit(1)

    syncer = FTPSync(
        host,
        port,
        user,
        passwd,
        remote_path,
        local_dir,
        dry_run=args.dry_run,
        manifest_path=repo_root / MANIFEST_NAME,
    )
    try:
        status = syncer.sync()
    except Exception as e:
        print(f"❌ Синхронизация прервана: {e}", file=sys.stderr)
        print(f"   Манифест {syncer.manifest_path} не изменён.", file=sys.stderr)
        sys.exit(1)
    sys.exit(status)


if __name__ == "__main__":
    main()
