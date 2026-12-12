"""python -m harness.ui [--port 8765] [--runs-dir runs]"""
from __future__ import annotations

import argparse
import logging
import sys
import webbrowser
from pathlib import Path

from .server import App, make_server


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="harness.ui")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--runs-dir", type=Path)
    ap.add_argument("--open", action="store_true", help="открыть браузер")
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # `bench` package for the fixture workspace
    app = App(a.runs_dir)
    if app.base.sandbox == "docker":
        from ..sandbox import SandboxError, cleanup_orphans, ensure_image
        try:
            ensure_image(app.base.sandbox_image)
            cleanup_orphans()
        except SandboxError as e:
            print(f"ВНИМАНИЕ: песочница Docker недоступна — {e}", file=sys.stderr, flush=True)
    try:
        srv = make_server(app, port=a.port)
    except OSError as e:
        print(f"Не удалось занять порт {a.port}: {e}. Вероятно, интерфейс уже запущен: http://127.0.0.1:{a.port}/ "
              f"— или укажите другой порт (--port).", file=sys.stderr, flush=True)
        return 2
    url = f"http://127.0.0.1:{a.port}/"
    print(f"Интерфейс агента: {url}  (запуски: {app.runs}, модель: {app.base.model or 'НЕ ЗАДАНА — заполните .env'})", flush=True)
    if a.open:
        webbrowser.open(url)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        for s in app.sessions.values():
            s.agent.stop()
            s.agent.close()
        for j in app.jobs.values():
            j.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
