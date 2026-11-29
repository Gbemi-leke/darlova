import sqlite3
import zipfile
from datetime import datetime
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand


class Command(BaseCommand):
    help = "Back up the database, member photos and private files into backups/ (keeps the newest 14)."

    def add_arguments(self, parser):
        parser.add_argument("--keep", type=int, default=14)

    def handle(self, *args, keep=14, **options):
        out_dir = Path(settings.BASE_DIR) / "backups"
        out_dir.mkdir(exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M")
        db_copy = out_dir / f"db-{stamp}.sqlite3"

        # A safe copy even while the site is running (SQLite's own backup feature).
        src = sqlite3.connect(settings.DATABASES["default"]["NAME"])
        dst = sqlite3.connect(db_copy)
        with dst:
            src.backup(dst)
        dst.close()
        src.close()

        archive = out_dir / f"darlova-{stamp}.zip"
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as z:
            z.write(db_copy, "db.sqlite3")
            for folder, name in ((settings.MEDIA_ROOT, "media"), (settings.PRIVATE_MEDIA_ROOT, "private_media")):
                folder = Path(folder)
                if folder.exists():
                    for f in folder.rglob("*"):
                        if f.is_file():
                            z.write(f, f"{name}/{f.relative_to(folder)}")
        db_copy.unlink()

        old = sorted(out_dir.glob("darlova-*.zip"))[:-keep]
        for f in old:
            f.unlink()
        size = archive.stat().st_size / 1024 / 1024
        self.stdout.write(self.style.SUCCESS(f"Backup saved: {archive.name} ({size:.1f} MB). Removed {len(old)} old backup(s)."))
