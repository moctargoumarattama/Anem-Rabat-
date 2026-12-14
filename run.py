"""Lanceur local VS Code pour l'application ANEM Rabat.

Utilisation :
- Ouvrez ce fichier dans VS Code puis cliquez sur le bouton Play (▶) en haut à droite
- Ou appuyez sur F5 (configuration .vscode/launch.json)
- Ou exécutez dans le terminal : python run.py
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import webbrowser
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
HOST = os.environ.get("ANEM_HOST", "127.0.0.1")
PORT = int(os.environ.get("ANEM_PORT", "8000"))


def _venv_python() -> Path | None:
    candidates = [
        BASE_DIR / ".venv" / "Scripts" / "python.exe",  # Windows
        BASE_DIR / ".venv" / "bin" / "python",          # Linux / macOS
    ]
    for path in candidates:
        if path.is_file():
            return path
    return None


def _ensure_venv() -> None:
    """Relance automatiquement dans .venv si VS Code utilise l'interpréteur global."""
    venv_py = _venv_python()
    if venv_py is None:
        return
    try:
        current = Path(sys.executable).resolve()
        target = venv_py.resolve()
    except OSError:
        return
    if current != target and os.environ.get("ANEM_REEXEC") != "1":
        env = os.environ.copy()
        env["ANEM_REEXEC"] = "1"
        raise SystemExit(subprocess.call([str(target), str(Path(__file__).resolve()), *sys.argv[1:]], env=env))


def main() -> None:
    _ensure_venv()
    os.chdir(BASE_DIR)

    # Initialise la base SQLite + médias WebP si besoin
    db_file = BASE_DIR / "data" / "anemrabat.db"
    if not db_file.is_file():
        print("[Init] Initialisation de la base SQLite et optimisation des médias...")
        from seed import seed_all
        seed_all()

    import uvicorn

    url = f"http://{HOST}:{PORT}"
    print("=" * 52)
    print("  ANEM Rabat — Serveur local démarré")
    print(f"  Site public : {url}")
    print(f"  Back-office : {url}/admin  (admin / anemrabat2026)")
    print("  Arrêt       : Ctrl + C")
    print("=" * 52)

    if "--check" in sys.argv:
        print("[OK] Vérification run.py réussie.")
        return

    if "--no-browser" not in sys.argv and os.environ.get("ANEM_NO_BROWSER") != "1":
        timer = threading.Timer(1.5, lambda: webbrowser.open(url))
        timer.daemon = True
        timer.start()

    uvicorn.run("main:app", host=HOST, port=PORT, reload=True)


if __name__ == "__main__":
    main()
