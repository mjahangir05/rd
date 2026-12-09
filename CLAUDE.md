# RentDesk: notes for Claude

A Flask app (`app.py`, `models.py`, `services.py`, `templates/`, `static/`) backed by SQLite.
The README explains how to set it up and run it.

## Workflow after every change

1. Run the tests:
   - Windows: `.venv\Scripts\python -m pytest -q`
   - Mac/Linux: `.venv/bin/python -m pytest -q`
2. If they fail, fix the problem before going on. Never skip or delete a test to make the suite pass.
3. If they pass, commit with a short message that says what changed and why.
4. Push to `main` with `git push origin main`.
   In a cloud session that has to work on a `claude/...` branch, push to that branch instead.

The local server is started with `flask --app app run --debug`, so it reloads on its own when files change. You don't need to restart it.

## Rules

- Never commit `instance/`: it holds the live database. It is already in `.gitignore`.
- Never delete or reset the database, or run `seed.py`, unless asked to.
- If a change needs the database schema to change, say so and explain how to migrate existing data. Don't silently require the database to be recreated.
- Keep to the existing style: server-rendered Jinja templates and plain JS/CSS in `static/`, with no new frameworks or build steps.
