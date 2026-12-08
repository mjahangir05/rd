# RentDesk

Rent collection, expenses and cash in hand for a small set of rental properties.
The owner and accountants sign in. Each accountant sees only the properties assigned to them.

- **Dashboard**: shows collected against expected rent, what is outstanding, due soon, overdue and in arrears. It also shows expenses, net income, occupancy, deposits held, cash in hand per accountant, the overdue list, a 12-month chart and a table by property.
- **Rent**: one row per tenancy for each month, with a big **Mark paid** button. **Months covered** records advance rent.
- **Expenses**: a standalone log. Tagging a property is optional; untagged expenses count as "General".
- **Admin**: properties, tenants (with an optional end date and an optional deposit), people, expense categories and payment methods.
- **Hide amounts**: the button in the header masks every ₹ figure on screen. Each device remembers its own setting.

Rent is due on the 1st of each month unless another day is set for a tenancy. Each month's rent entries are created when a page loads, so no scheduled job is needed.

## Run it on your computer

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python seed.py --demo            # made-up data to try it out
.venv/bin/flask --app app run              # open http://127.0.0.1:5000
```

Demo logins:
- Owner: `owner@example.com` / `owner-demo-1`
- Accountant: `menon@example.com` / `accountant-demo-1`

For real use, start with an empty database instead:

```bash
rm -rf instance
.venv/bin/python seed.py --owner-email you@example.com --owner-name "Your name"
```

This creates the standard lists and your owner login, and asks for a password. Then go to **Admin** and add:
- your accountants (People)
- your properties, with the accountant who collects for each
- your tenants

Run the tests with `.venv/bin/python -m pytest -q`.

## Put it online (PythonAnywhere, about $5 a month)

1. Sign up for a **Hacker** account at pythonanywhere.com. The free tier works for a trial, but it expires unless you renew it.
2. Open a **Bash console** and upload the project. Either upload a zip under **Files** and unzip it, or `git clone` your copy. The project should end up in `~/rentdesk`.
3. In the console, run:
   ```bash
   cd ~/rentdesk
   python3.12 -m venv .venv
   .venv/bin/pip install -r requirements.txt
   .venv/bin/python seed.py --owner-email you@example.com --owner-name "Your name"
   ```
4. Go to **Web → Add a new web app → Manual configuration → Python 3.12**. Then:
   - Set **Virtualenv** to `/home/<you>/rentdesk/.venv`.
   - Open the **WSGI configuration file**, replace its contents with the lines below, and save:
     ```python
     import os, sys
     sys.path.insert(0, "/home/<you>/rentdesk")
     os.environ["RENTDESK_HTTPS"] = "1"
     from app import app as application
     ```
   - Under **Static files**, map URL `/static/` to `/home/<you>/rentdesk/static`.
   - Turn on **Force HTTPS**.
5. Click **Reload**. Open `https://<you>.pythonanywhere.com` and sign in.

Send your accountants the address and the passwords you set for them in Admin → People.

## Backups

All the data is in one file: `instance/rentdesk.db`. To back it up, download that file from the PythonAnywhere **Files** tab, for example once a month. To restore, upload it back to the same place and click **Reload**.

`instance/secret_key` signs the login cookies. It is created on first run. If you lose it, everyone just has to sign in again.

## Security notes

- Passwords are stored hashed. After 5 wrong passwords, that account's sign-in pauses for 15 minutes.
- "Keep me signed in" lasts 30 days. Without it, the session ends when the browser closes.
- Every form is protected against cross-site requests.
- Forgotten passwords: the owner sets a new one in Admin → People. There is no email reset.
- Hide amounts only masks the screen. It is not a security control.

## Files

| File | What it holds |
|---|---|
| `app.py` | routes, sign in and formatting (including the `money` helper used by Hide amounts) |
| `models.py` | the 10 database tables |
| `services.py` | rent charges, status rules, advance payments, cash in hand and dashboard figures |
| `templates/` | the pages; `admin/` has one template per tab |
| `static/app.css` | the green, gold and ivory styling |
| `static/vendor/` | a bundled copy of Chart.js (MIT licence) |
| `seed.py` | the owner login, standard lists and demo data |
| `tests/test_core.py` | the tests |
