"""Paths shared by the git and npm entry points."""
import json
import os
from datetime import datetime
from pathlib import Path

HOME = os.path.expanduser("~")
BASE = str(Path(__file__).resolve().parents[2])
DATA_DIR = os.path.join(BASE, "data")
DB_PATH = os.environ.get("AIHUB_DB") or os.path.join(DATA_DIR, "hub.db")
RUN_DIR = os.path.join(DATA_DIR, "run")
GROUPS_DIR = os.path.join(HOME, "Documents", "aihub-groups")
WINDOWS = os.name == "nt"
with open(os.path.join(BASE, "package.json"), encoding="utf-8") as manifest:
    VERSION = json.load(manifest)["version"]


def now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")
