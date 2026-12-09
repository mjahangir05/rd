# RentDesk

Rent collection, expenses and cash in hand for a small set of rental properties.
The owner and accountants sign in. Each accountant sees only the properties assigned to them.

- **Dashboard**: shows collected against expected rent and a colour bar of paid, due soon, outstanding, overdue and laggard amounts. It also shows net income (rent collected less expenses), "Received by you" (bank/UPI rent plus cash handed over), cash in hand per accountant, a laggards list, a 12-month chart and a table by property. You can filter it by property group.
- **Rent**: enter the **amount** received. **Months covered** fills the amount in for you. Money goes to the oldest unpaid month first; a month that isn't fully covered shows as *part paid*, and any extra pays future months in advance.
- **Expenses**: tag each expense with a property group (or leave it as General), and record who was paid.
- **Admin**: Properties & tenants (a property and its tenant are added in one form), Groups, People (Owner, Accountant, Staff), Expense categories and Payment methods. Everything can be edited or deleted. Records that other records depend on can be deactivated instead.
- **Hide amounts**: the eye icon in the header masks every ₹ figure on screen. Each device remembers its own setting.

**Rent status** counts days from the due date, which is the 1st unless another day is set:

| Status | Days after the due date |
|---|---|
| Due soon | 0–14 (up to the 15th) |
| Outstanding | 15–29 (up to the 30th) |
| Overdue | 30–89 |
| Laggard | 90 or more |

Each month's rent entries are created when a page loads, so no scheduled job is needed.

## Updating from an earlier version

This version stores payments differently from the first one. On Windows, delete the `instance` folder, then run `.venv\Scripts\python seed.py --demo` again. On a Mac, run `rm -rf instance` and `.venv/bin/python seed.py --demo`. If you start the app with an old database, it stops and tells you to do this.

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
