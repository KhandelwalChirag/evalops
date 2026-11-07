"""ASGI entry point for uvicorn: ``uvicorn benchy.server:app``."""

from benchy.api import create_app

app = create_app()
