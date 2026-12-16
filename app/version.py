"""Use the checkout version after git updates, even with an older installed wheel."""
from importlib.metadata import version
from pathlib import Path
import tomllib


_project = Path(__file__).resolve().parents[1] / "pyproject.toml"
if _project.is_file():
    VERSION = tomllib.loads(_project.read_text(encoding="utf-8"))["project"]["version"]
else:
    VERSION = version("event-data-export")
