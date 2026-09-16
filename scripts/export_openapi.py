import json
import sys
from importlib import import_module
from pathlib import Path

from fastapi import FastAPI


def load_application() -> FastAPI:
    repository_root = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(repository_root))
    application = import_module("app.main").app
    if not isinstance(application, FastAPI):
        raise TypeError("app.main.app must be a FastAPI application")
    return application


def main() -> None:
    app = load_application()
    output_path = Path("contracts/openapi.json")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(app.openapi(), indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
