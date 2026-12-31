"""Kedamawi Resort Flask application package.

The existing route handlers are kept together during this compatibility migration;
new features should be implemented as blueprints under app/routes and services.
"""
from .legacy import app


def create_app():
    """Return the configured Flask application.

    This transitional factory preserves the existing route registrations and
    database initialization while the legacy views are incrementally split.
    """
    return app
