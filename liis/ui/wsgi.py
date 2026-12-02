"""Gunicorn entry point: ``gunicorn liis.ui.wsgi:app``."""

from liis.ui.app import create_app

app = create_app()
