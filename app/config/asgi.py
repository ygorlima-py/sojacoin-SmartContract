"""ASGI config for SojaCoin project.

Exposes the module-level ``application`` callable used by ``uvicorn`` so async
views (such as SSE streams in ``agents``) execute concurrently without blocking
WSGI worker threads. In ``DEBUG`` mode, ``ASGIStaticFilesHandler`` serves
``/static/`` assets while keeping ``MEDIA_ROOT`` private behind view guards.
"""

from __future__ import annotations

import os
from typing import Any

from django.conf import settings
from django.contrib.staticfiles.handlers import ASGIStaticFilesHandler
from django.core.asgi import get_asgi_application

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")


def build_asgi_application(*, debug: bool | None = None) -> Any:
    """Build the ASGI callable, wrapping static files only when ``debug`` is True."""

    django_application = get_asgi_application()
    use_static_handler = settings.DEBUG if debug is None else bool(debug)
    # Why: uvicorn does not run runserver's automatic static middleware; wrap with
    # ASGIStaticFilesHandler in DEBUG so local CSS/JS and admin assets still load.
    if use_static_handler:
        return ASGIStaticFilesHandler(django_application)
    return django_application


application = build_asgi_application()
