"""ReguRadar India.

Updates: a file named app-update.zip in the data folder is unpacked over the app's code the next time the app
starts (or reloads), then renamed to app-update.applied. Only paths under app/ are taken from it.
"""
import os
import zipfile
from pathlib import Path


def _apply_update() -> None:
    here = Path(__file__).resolve().parent
    data = Path(os.environ.get("DATA_DIR", "./data")).resolve()
    z = data / "app-update.zip"
    if not z.is_file():
        return
    try:
        with zipfile.ZipFile(z) as zf:
            n = 0
            for m in zf.infolist():
                parts = m.filename.replace("\\", "/").split("/")
                if m.is_dir() or not m.filename.startswith("app/") or ".." in parts or m.filename.startswith("/"):
                    continue
                target = here.parent.joinpath(*parts)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(zf.read(m))
                n += 1
        os.replace(z, z.with_suffix(".applied"))
        print(f"update: {n} app files replaced from data/app-update.zip", flush=True)
    except Exception as e:  # a bad archive must not stop the app from starting
        print(f"update: not applied ({e.__class__.__name__}: {e})", flush=True)


_apply_update()
