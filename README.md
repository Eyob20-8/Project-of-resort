# Kedamawi Resort

Flask-based resort booking and administration application.

## Run locally

1. Create and activate a virtual environment.
2. Install dependencies: `pip install -r requirements.txt`.
3. Copy `.env.example` to `.env` and set a long random `FLASK_SECRET_KEY`.
4. Set `CHAPA_SECRET_KEY` to a Chapa test key for payment testing.
5. Start the application: `python run.py`.

The SQLite database is stored under Flask's `instance/` directory. Uploaded
profile images remain under `app/static/uploads/`. Payment evidence is stored
privately under `instance/payment_evidence/` and must only be served through
the authenticated admin route.

## Structure

- `app/legacy.py`: existing route handlers retained during incremental migration.
- `app/routes/payments.py`: payment and admin-review blueprint.
- `app/templates/`: Jinja templates.
- `app/static/`: CSS, JavaScript and public image assets.
- `app/config.py`: environment-backed configuration reference.
- `tests/`: automated tests.

This is an incremental restructuring, not a completed domain-model migration.
The existing SQLite schema and Chapa integration must be validated against a
backed-up local database and Chapa test credentials before production use.
