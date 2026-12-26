"""Canonical application paths (keeps the original app.path module compatible)."""
from app.path import DATA_DIR, DATABASE_FILE, PROJECT_ROOT, UPLOAD_DIR

__all__ = ["DATA_DIR", "DATABASE_FILE", "PROJECT_ROOT", "UPLOAD_DIR"]
