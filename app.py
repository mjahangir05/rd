"""RentDesk: rent collection, expenses and cash in hand for a small set of rental properties."""
import os
import secrets
from datetime import date, datetime, timedelta, timezone
from functools import wraps

from flask import (Flask, abort, flash, redirect, render_template, request, send_from_directory, session,
                   url_for)
from flask_login import (LoginManager, current_user, login_required, login_user, logout_user)
from markupsafe import Markup, escape
from sqlalchemy import inspect

import services as S
from models import (ROLE_LABELS, CashHandover, Category, Deposit, Expense, Payment, PaymentMethod, Property,
                    PropertyGroup, RentCharge, Tenancy, Tenant, User, db)

MAX_FAILED_LOGINS = 5
LOCKOUT = timedelta(minutes=15)
ADMIN_TABS = [("properties", "Properties & tenants"), ("groups", "Groups"), ("people", "People"),
              ("categories", "Expense categories"), ("methods", "Payment methods")]
OLD_DB_MESSAGE = ("This database was made by an earlier version of RentDesk. Delete the 'instance' folder "
                  "and run seed.py again (see README).")


# ---------------------------------------------------------------- formatting

def indian_number(n):
    n = int(round(n or 0))
    sign = "-" if n < 0 else ""
    s = str(abs(n))
    if len(s) > 3:
        head, tail = s[:-3], s[-3:]
        parts = []
        while len(head) > 2:
            parts.insert(0, head[-2:])
            head = head[:-2]
        if head:
            parts.insert(0, head)
        s = ",".join(parts) + "," + tail
    return sign + s


def money(n, currency="INR"):
    """Format an amount Indian-style and wrap it so the Hide amounts toggle can mask it."""
    symbol = {"INR": "₹", "GBP": "£"}.get(currency, currency + " ")
    text = f"{'-' if (n or 0) < 0 else ''}{symbol}{indian_number(abs(n or 0))}"
    return Markup(f'<span class="amt"><span class="amt-v">{escape(text)}</span>'
                  f'<span class="amt-m" aria-label="hidden amount">{symbol} ••••</span></span>')


def fmt_date(d, fmt="%-d %b %Y"):
    """Format a date. "%-d" (day without a leading zero) is filled in here because Windows strftime lacks it."""
    if not d:
        return ""
    return d.strftime(fmt.replace("%-d", str(d.day)))


def parse_amount(v):
    v = (v or "").replace(",", "").replace("₹", "").strip()
    if not v:
        return None
    try:
        n = round(float(v))
    except ValueError:
        return None
    return n if n >= 0 else None


def parse_date(v):
    try:
        return datetime.strptime((v or "").strip(), "%Y-%m-%d").date()
    except ValueError:
        return None


def parse_int(v, default=0):
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def ordinal(n):
    return f"{n}{'th' if 11 <= n % 100 <= 13 else {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th')}"


# ---------------------------------------------------------------- app factory

def create_app(config=None):
    app = Flask(__name__, instance_relative_config=True)
    os.makedirs(app.instance_path, exist_ok=True)
    app.config.update(
        SQLALCHEMY_DATABASE_URI=os.environ.get(
            "RENTDESK_DB", "sqlite:///" + os.path.join(app.instance_path, "rentdesk.db")),
        SECRET_KEY=os.environ.get("RENTDESK_SECRET") or _secret_key(app.instance_path),
        REMEMBER_COOKIE_DURATION=timedelta(days=30),
        REMEMBER_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=os.environ.get("RENTDESK_HTTPS") == "1",
        REMEMBER_COOKIE_SECURE=os.environ.get("RENTDESK_HTTPS") == "1",
        TODAY=None,  # tests can pin "today"
    )
    if config:
        app.config.update(config)

    db.init_app(app)
    login = LoginManager(app)
    login.login_view = "login"
    login.login_message = None

    @login.user_loader
    def load_user(uid):
        return db.session.get(User, int(uid))

    with app.app_context():
        insp = inspect(db.engine)
        if insp.has_table("rent_charge") and "paid_on" in {c["name"] for c in insp.get_columns("rent_charge")}:
            raise SystemExit(OLD_DB_MESSAGE)
        db.create_all()

    def today():
        return app.config["TODAY"] or date.today()

    app.jinja_env.filters.update(money=money, d=fmt_date, ordinal=ordinal, inr=indian_number)
    app.jinja_env.globals.update(period_label=S.period_label, charge_status=S.charge_status,
                                 admin_tabs=ADMIN_TABS, role_labels=ROLE_LABELS, owed_months=S.owed_months)

    # ------------------------------------------------------------ CSRF (small, no extra package)
    def csrf_token():
        if "_csrf" not in session:
            session["_csrf"] = secrets.token_urlsafe(32)
        return session["_csrf"]

    app.jinja_env.globals["csrf_token"] = csrf_token

    @app.before_request
    def before():
        if request.method == "POST" and not app.config.get("TESTING_NO_CSRF"):
            sent = request.form.get("_csrf", "")
            if not sent or not secrets.compare_digest(sent, session.get("_csrf", "")):
                abort(400, "Form expired. Go back, reload the page and try again.")
        if current_user.is_authenticated and request.endpoint not in ("static", "login", "logout", "favicon"):
            S.ensure_charges(today())

    @app.context_processor
    def inject():
        return {"today": today(), "current_period": S.period_of(today()), "year": today().year}

    def owner_required(f):
        @wraps(f)
        def wrapper(*a, **kw):
            if not current_user.is_owner:
                abort(403)
            return f(*a, **kw)
        return wrapper

    def selected_period():
        cur = S.period_of(today())
        p = request.args.get("month", cur)
        if not S.valid_period(p) or p > cur:
            p = cur
        return p

    def selected_group():
        g = request.args.get("group", "")
        return g if g == "none" or g.isdigit() else ""

    def month_nav(p):
        cur = S.period_of(today())
        nxt = S.add_months(p, 1)
        return {"prev": S.add_months(p, -1), "next": nxt if nxt <= cur else None, "label": S.period_label(p)}

    def get_prop(pid):
        prop = db.session.get(Property, pid) or abort(404)
        if not S.can_see_property(current_user, prop):
            abort(403)
        return prop

    def get_tenancy(tid):
        t = db.session.get(Tenancy, tid) or abort(404)
        if not S.can_see_property(current_user, t.property):
            abort(403)
        return t

    def active_methods():
        return PaymentMethod.query.filter_by(active=True).order_by(PaymentMethod.id).all()

    def back(default):
        nxt = request.form.get("next") or ""
        return redirect(nxt if nxt.startswith("/") and not nxt.startswith("//") else default)

    @app.route("/favicon.ico")
    def favicon():
        return send_from_directory(app.static_folder, "favicon.svg", mimetype="image/svg+xml")

    # ------------------------------------------------------------ sign in
    @app.route("/login", methods=["GET", "POST"])
    def login():
        if current_user.is_authenticated:
            return redirect(url_for("dashboard"))
        error = None
        email = ""
        if request.method == "POST":
            email = request.form.get("email", "").strip().lower()
            user = User.query.filter(db.func.lower(User.email) == email).first()
            now = datetime.now(timezone.utc).replace(tzinfo=None)
            if user and user.locked_until and user.locked_until > now:
                mins = int((user.locked_until - now).total_seconds() // 60) + 1
                error = f"Too many attempts. Try again in {mins} minute{'s' if mins != 1 else ''}."
            elif user and user.is_active and user.check_password(request.form.get("password", "")):
                user.failed_logins = 0
                user.locked_until = None
                db.session.commit()
                login_user(user, remember=bool(request.form.get("remember")))
                return redirect(url_for("dashboard"))
            else:
                if user:
                    user.failed_logins = (user.failed_logins or 0) + 1
                    if user.failed_logins >= MAX_FAILED_LOGINS:
                        user.locked_until = now + LOCKOUT
                        user.failed_logins = 0
                    db.session.commit()
                error = "That email and password don't match. Try again."
        return render_template("login.html", error=error, email=email)

    @app.route("/logout", methods=["POST"])
    def logout():
        logout_user()
        return redirect(url_for("login"))

    # ------------------------------------------------------------ dashboard
    @app.route("/")
    @login_required
    def dashboard():
        p = selected_period()
        g = selected_group()
        m = S.dashboard(current_user, p, today(), g)
        return render_template("dashboard.html", m=m, p=p, g=g, nav=month_nav(p), groups=S.groups(),
                               cash=S.cash_summary(current_user))

    @app.route("/handover", methods=["POST"])
    @login_required
    def handover():
        op_id = parse_int(request.form.get("operator_id"), current_user.id)
        if not current_user.is_owner and op_id != current_user.id:
            abort(403)
        op = db.session.get(User, op_id) or abort(404)
        amount = parse_amount(request.form.get("amount"))
        d = parse_date(request.form.get("date")) or today()
        if not amount:
            flash("Enter the amount handed over.", "error")
        else:
            db.session.add(CashHandover(operator_id=op.id, date=d, amount=amount,
                                        to=(request.form.get("to") or "").strip() or None,
                                        reference=(request.form.get("reference") or "").strip() or None,
                                        note=request.form.get("note") or None))
            db.session.commit()
            flash(Markup(f"Handover of {money(amount)} from {escape(op.name)} recorded."), "ok")
        return back(url_for("dashboard"))

    # ------------------------------------------------------------ rent
    RENT_FILTERS = [("all", "All"), ("paid", "Paid"), ("due", "Due soon"), ("outstanding", "Outstanding"),
                    ("overdue", "Overdue"), ("laggard", "Laggard")]

    @app.route("/rent")
    @login_required
    def rent():
        p = selected_period()
        g = selected_group()
        status = request.args.get("status", "all")
        op = request.args.get("operator", "")
        as_of = min(today(), S.period_end(p))
        base = S.charges_query(current_user, g)
        if current_user.is_owner and op.isdigit():
            base = base.filter(Property.operator_id == int(op))
        rows = [{"c": c, "st": S.charge_status(c, as_of)}
                for c in base.filter(RentCharge.period == p).order_by(Property.name).all()]
        earlier = [{"c": c, "st": S.charge_status(c, as_of)}
                   for c in base.filter(RentCharge.period < p).order_by(RentCharge.period).all() if c.balance > 0]
        # "Paid" counts this month only; the late bands also count unpaid months from earlier.
        counts = {"all": len(rows), "paid": sum(1 for r in rows if S.bucket(r["st"][0]) == "paid")}
        for k, _ in RENT_FILTERS[2:]:
            counts[k] = sum(1 for r in rows + earlier if r["st"][0] == k)
        if status == "paid":
            rows = [r for r in rows if S.bucket(r["st"][0]) == "paid"]
        elif status != "all":
            rows = [r for r in rows + earlier if r["st"][0] == status]
            earlier = []
        bar, bar_total = S.status_breakdown(base.all(), p, as_of)
        return render_template("rent.html", rows=rows, earlier=earlier, p=p, g=g, nav=month_nav(p), status=status,
                               counts=counts, op=op, methods=active_methods(), filters=RENT_FILTERS,
                               groups=S.groups(), bar=bar, bar_total=bar_total,
                               operators=User.query.filter_by(role="operator").order_by(User.name).all())

    @app.route("/tenancy/<int:tid>/pay", methods=["POST"])
    @login_required
    def pay(tid):
        t = get_tenancy(tid)
        f = request.form
        method = db.session.get(PaymentMethod, parse_int(f.get("method_id")))
        amount = parse_amount(f.get("amount"))
        paid_on = parse_date(f.get("paid_on")) or today()
        if not method:
            flash("Choose how the rent was paid.", "error")
        elif not amount:
            flash("Enter the amount received.", "error")
        else:
            pay_ = S.apply_payment(t, amount, paid_on, method, current_user, f.get("reference"), f.get("note"))
            months = sorted({a.charge.period for a in pay_.allocations})
            span = ""
            if months:
                span = S.period_label(months[0], True) + (
                    " to " + S.period_label(months[-1], True) if len(months) > 1 else "")
            msg = f"{escape(t.tenant.name)}: {money(amount)} recorded"
            if span:
                msg += f", applied to {span}"
            part = [a.charge for a in pay_.allocations if not a.charge.is_paid]
            if part:
                msg += f". {S.period_label(part[0].period, True)} is part paid, {money(part[0].balance)} left"
            if pay_.unallocated:
                msg += f". {money(pay_.unallocated)} is beyond the tenancy's end and kept as credit"
            flash(Markup(msg + "."), "ok")
        return back(url_for("rent"))

    @app.route("/payment/<int:pid>/undo", methods=["POST"])
    @login_required
    def undo(pid):
        pay_ = db.session.get(Payment, pid) or abort(404)
        if not S.can_see_property(current_user, pay_.tenancy.property):
            abort(403)
        amount = pay_.amount
        S.undo_payment(pay_, today())
        flash(Markup(f"Payment of {money(amount)} undone."), "ok")
        return back(url_for("rent"))

    # ------------------------------------------------------------ property detail
    @app.route("/property/<int:pid>")
    @login_required
    def property_detail(pid):
        prop = get_prop(pid)
        t = prop.active_tenancy(today())
        charges = (RentCharge.query.join(Tenancy).filter(Tenancy.property_id == prop.id)
                   .order_by(RentCharge.period.desc()).all())
        payments = (Payment.query.join(Tenancy).filter(Tenancy.property_id == prop.id)
                    .order_by(Payment.date.desc(), Payment.id.desc()).all())
        p = S.period_of(today())
        fy = S.fy_start(p)
        past = [x for x in prop.tenancies if x is not t]
        refundable = [d for d in (x.deposit for x in prop.tenancies) if d and not d.refunded_on]
        prepaid = [c for x in past for c in S.prepaid_after_end(x)]
        return render_template(
            "property_detail.html", prop=prop, t=t, charges=charges, payments=payments,
            arrears=sum(c.balance for c in charges if c.period <= p),
            ytd=sum(min(c.paid, c.amount) for c in charges if fy <= c.period <= p),
            advance_to=S.paid_in_advance_to(t, today()) if t else None, past=past, refundable=refundable,
            prepaid=prepaid, methods=active_methods())

    @app.route("/tenancy/<int:tid>/end", methods=["POST"])
    @login_required
    def end_tenancy(tid):
        t = get_tenancy(tid)
        d = parse_date(request.form.get("end_date"))
        if not d or d < t.start_date:
            flash("Enter a move-out date on or after the start date.", "error")
        else:
            prepaid = S.end_tenancy(t, d)
            msg = f"Tenancy for {t.tenant.name} ends on {fmt_date(d)}. No rent will be charged after that month."
            if prepaid:
                msg += f" {len(prepaid)} month(s) already paid after that are listed for refund."
            flash(msg, "ok")
        return back(url_for("property_detail", pid=t.property_id))

    @app.route("/deposit/<int:did>/refund", methods=["POST"])
    @login_required
    def deposit_refund(did):
        dep = db.session.get(Deposit, did) or abort(404)
        if not S.can_see_property(current_user, dep.tenancy.property):
            abort(403)
        deductions = parse_amount(request.form.get("deductions")) or 0
        refunded = parse_amount(request.form.get("refunded_amount"))
        if refunded is None:
            refunded = max(dep.amount - deductions, 0)
        if refunded + deductions > dep.amount:
            flash("Refund plus deductions can't be more than the deposit.", "error")
            return back(url_for("property_detail", pid=dep.tenancy.property_id))
        dep.refunded_on = parse_date(request.form.get("refunded_on")) or today()
        dep.refunded_amount = refunded
        dep.deductions = deductions
        dep.deduction_note = request.form.get("deduction_note") or None
        dep.refund_method = db.session.get(PaymentMethod, parse_int(request.form.get("method_id")))
        dep.refunded_by_id = current_user.id
        db.session.commit()
        flash(Markup(f"Deposit refund of {money(refunded)} recorded."), "ok")
        return back(url_for("property_detail", pid=dep.tenancy.property_id))

    @app.route("/tenancy/<int:tid>/deposit", methods=["POST"])
    @login_required
    def add_deposit(tid):
        t = get_tenancy(tid)
        amount = parse_amount(request.form.get("dep_amount"))
        if t.deposit or not amount:
            flash("Enter a deposit amount.", "error")
        else:
            _add_deposit(t, amount, request.form)
            db.session.commit()
            flash(Markup(f"Deposit of {money(amount)} recorded."), "ok")
        return back(url_for("property_detail", pid=t.property_id))

    def _add_deposit(t, amount, form):
        db.session.add(Deposit(tenancy=t, amount=amount,
                               received_on=parse_date(form.get("dep_received_on")) or t.start_date,
                               method_id=parse_int(form.get("dep_method_id")) or None,
                               recorded_by_id=current_user.id, note=form.get("dep_note") or None))

    # ------------------------------------------------------------ expenses
    @app.route("/expenses")
    @login_required
    def expenses():
        p = selected_period()
        g = selected_group()
        cat = request.args.get("category", "")
        q = S.expenses_query(current_user, g).filter(Expense.date >= S.period_start(p),
                                                     Expense.date <= S.period_end(p))
        if cat.isdigit():
            q = q.filter(Expense.category_id == int(cat))
        rows = q.order_by(Expense.date.desc(), Expense.id.desc()).all()
        payers = User.query.filter(User.active.is_(True)).order_by(User.role, User.name).all()
        return render_template("expenses.html", rows=rows, total=sum(e.amount for e in rows), p=p, g=g,
                               nav=month_nav(p), cat=cat, groups=S.groups(),
                               categories=Category.query.filter_by(active=True).order_by(Category.name).all(),
                               all_categories=Category.query.order_by(Category.name).all(),
                               methods=active_methods(), payers=payers)

    @app.route("/expenses/add", methods=["POST"])
    @login_required
    def add_expense():
        f = request.form
        amount = parse_amount(f.get("amount"))
        d = parse_date(f.get("date"))
        cat = db.session.get(Category, parse_int(f.get("category_id")))
        group_id = parse_int(f.get("group_id")) or None
        if group_id and not db.session.get(PropertyGroup, group_id):
            abort(400)
        if not (amount and d and cat):
            flash("Date, category and amount are needed.", "error")
            return back(url_for("expenses"))
        db.session.add(Expense(date=d, amount=amount, category=cat, description=f.get("description") or None,
                               group_id=group_id, paid_to=(f.get("paid_to") or "").strip() or None,
                               method_id=parse_int(f.get("method_id")) or None,
                               paid_by_id=parse_int(f.get("paid_by_id")) or None, recorded_by_id=current_user.id))
        db.session.commit()
        flash(Markup(f"Expense of {money(amount)} added."), "ok")
        return back(url_for("expenses", month=S.period_of(d)))

    @app.route("/expenses/<int:eid>/remove", methods=["POST"])
    @login_required
    def remove_expense(eid):
        e = db.session.get(Expense, eid) or abort(404)
        if not (current_user.is_owner or e.recorded_by_id == current_user.id):
            abort(403)
        db.session.delete(e)
        db.session.commit()
        flash("Expense deleted.", "ok")
        return back(url_for("expenses"))

    # ------------------------------------------------------------ admin
    @app.route("/admin")
    @login_required
    def admin():
        return redirect(url_for("admin_tab", tab="properties"))

    @app.route("/admin/<tab>")
    @login_required
    def admin_tab(tab):
        if tab not in dict(ADMIN_TABS):
            abort(404)
        if tab != "properties" and not current_user.is_owner:
            abort(403)
        ctx = {"tab": tab, "methods": active_methods(), "groups": S.groups()}
        if tab == "properties":
            g = selected_group()
            ctx["g"] = g
            ctx["properties"] = S.visible_properties(current_user, include_archived=True, group_id=g)
            ctx["operators"] = User.query.filter_by(role="operator", active=True).order_by(User.name).all()
            statuses = {}
            for prop in ctx["properties"]:
                t = prop.active_tenancy(today())
                if t:
                    owed = [c for c in t.charges if c.balance > 0 and c.period <= S.period_of(today())]
                    worst = max(owed, key=lambda c: S.charge_status(c, today())[2], default=None)
                    statuses[prop.id] = (S.charge_status(worst, today()) if worst else ("paid", "Paid", 0),
                                         sum(c.balance for c in owed))
            ctx["statuses"] = statuses
        elif tab == "groups":
            ctx["counts"] = {grp.id: (len(grp.properties), Expense.query.filter_by(group_id=grp.id).count())
                             for grp in ctx["groups"]}
        elif tab == "people":
            ctx["people"] = User.query.order_by(User.active.desc(), User.role, User.name).all()
        elif tab == "categories":
            ctx["items"] = Category.query.order_by(Category.active.desc(), Category.name).all()
        elif tab == "methods":
            ctx["items"] = PaymentMethod.query.order_by(PaymentMethod.active.desc(), PaymentMethod.id).all()
        return render_template(f"admin/{tab}.html", **ctx)

    # properties & tenants
    def _property_from_form(prop, f):
        prop.name = f.get("name", "").strip()
        prop.group_id = parse_int(f.get("group_id")) or None
        prop.address = f.get("address") or None
        prop.city = f.get("city") or None
        prop.country = f.get("country") or "India"
        prop.operator_id = parse_int(f.get("operator_id")) or None
        prop.notes = f.get("notes") or None
        return bool(prop.name)

    def _tenancy_from_form(prop, f):
        """Validate and build a tenancy from the tenant part of a form. Returns (tenancy or None, error)."""
        name = (f.get("tenant_name") or "").strip()
        if not name:
            return None, None  # tenant part left blank
        rent_amt = parse_amount(f.get("monthly_rent"))
        start = parse_date(f.get("start_date"))
        end = parse_date(f.get("end_date"))
        due_day = parse_int(f.get("due_day"), 1)
        missing = [lbl for ok, lbl in ((rent_amt, "monthly rent"), (start, "start date")) if not ok]
        if missing:
            return None, "Please add the " + " and ".join(missing) + "."
        if end and end < start:
            return None, "The end date must be after the start date."
        if not 1 <= due_day <= 28:
            return None, "Due day must be between 1 and 28."
        tenant = Tenant(name=name, phone=f.get("phone") or None, email=f.get("email") or None,
                        id_note=f.get("id_note") or None)
        return Tenancy(property=prop, tenant=tenant, monthly_rent=rent_amt, due_day=due_day, start_date=start,
                       end_date=end), None

    @app.route("/admin/properties/add", methods=["POST"])
    @login_required
    @owner_required
    def add_property():
        f = request.form
        prop = Property()
        if not _property_from_form(prop, f):
            flash("A property needs a name.", "error")
            return redirect(url_for("admin_tab", tab="properties") + "#add")
        t, err = _tenancy_from_form(prop, f)
        if err:
            flash(err, "error")
            return redirect(url_for("admin_tab", tab="properties") + "#add")
        db.session.add(prop)
        msg = f"{prop.name} added"
        if t:
            db.session.add(t)
            dep = parse_amount(f.get("dep_amount"))
            if dep:
                _add_deposit(t, dep, f)
            msg += f" and let to {t.tenant.name}. Rent is charged from {S.period_label(S.period_of(t.start_date))}"
        else:
            msg += ". It is vacant until you add a tenant"
        db.session.commit()
        S.ensure_charges(today())
        flash(msg + ".", "ok")
        return redirect(url_for("admin_tab", tab="properties"))

    @app.route("/admin/properties/<int:pid>/edit", methods=["POST"])
    @login_required
    @owner_required
    def edit_property(pid):
        prop = db.session.get(Property, pid) or abort(404)
        if _property_from_form(prop, request.form):
            db.session.commit()
            flash(f"{prop.name} saved.", "ok")
        else:
            db.session.rollback()
            flash("A property needs a name.", "error")
        return back(url_for("admin_tab", tab="properties"))

    @app.route("/admin/properties/<int:pid>/tenant", methods=["POST"])
    @login_required
    def add_tenant(pid):
        prop = get_prop(pid)
        if not prop.is_vacant(today()) or prop.archived:
            flash(f"{prop.name} already has a tenant. End that tenancy first.", "error")
            return back(url_for("admin_tab", tab="properties"))
        t, err = _tenancy_from_form(prop, request.form)
        if err or not t:
            flash(err or "Please add the tenant's name.", "error")
            return back(url_for("admin_tab", tab="properties"))
        db.session.add(t)
        dep = parse_amount(request.form.get("dep_amount"))
        if dep:
            _add_deposit(t, dep, request.form)
        db.session.commit()
        S.ensure_charges(today())
        flash(f"{t.tenant.name} added to {prop.name}. Rent is charged from "
              f"{S.period_label(S.period_of(t.start_date))}.", "ok")
        return back(url_for("admin_tab", tab="properties"))

    @app.route("/admin/properties/<int:pid>/delete", methods=["POST"])
    @login_required
    @owner_required
    def delete_property(pid):
        prop = db.session.get(Property, pid) or abort(404)
        name = prop.name
        S.delete_property(prop)
        flash(f"{name} deleted, with its tenancies, rent history, payments and deposits.", "ok")
        return redirect(url_for("admin_tab", tab="properties"))

    @app.route("/admin/properties/<int:pid>/archive", methods=["POST"])
    @login_required
    @owner_required
    def archive_property(pid):
        prop = db.session.get(Property, pid) or abort(404)
        if not prop.archived and not prop.is_vacant(today()):
            flash("End the tenancy before archiving this property.", "error")
        else:
            prop.archived = not prop.archived
            db.session.commit()
            flash(f"{prop.name} {'archived' if prop.archived else 'restored'}.", "ok")
        return redirect(url_for("admin_tab", tab="properties"))

    @app.route("/admin/tenancies/<int:tid>/edit", methods=["POST"])
    @login_required
    def edit_tenancy(tid):
        t = get_tenancy(tid)
        f = request.form
        t.tenant.name = (f.get("tenant_name") or "").strip() or t.tenant.name
        t.tenant.phone = f.get("phone") or None
        t.tenant.email = f.get("email") or None
        t.tenant.id_note = f.get("id_note") or None
        new_rent = parse_amount(f.get("monthly_rent"))
        if new_rent:
            t.monthly_rent = new_rent  # existing months keep their amount; new months use the new rent
        due = parse_int(f.get("due_day"), t.due_day)
        if 1 <= due <= 28:
            t.due_day = due
        end = parse_date(f.get("end_date"))
        if end and end < t.start_date:
            db.session.rollback()
            flash("The end date must be after the start date.", "error")
            return back(url_for("admin_tab", tab="properties"))
        db.session.commit()
        if end != t.end_date:
            if end:
                S.end_tenancy(t, end)
            else:
                t.end_date = None
                db.session.commit()
        flash(f"{t.tenant.name} saved.", "ok")
        return back(url_for("admin_tab", tab="properties"))

    @app.route("/admin/tenancies/<int:tid>/delete", methods=["POST"])
    @login_required
    @owner_required
    def delete_tenancy(tid):
        t = db.session.get(Tenancy, tid) or abort(404)
        name, pid = t.tenant.name, t.property_id
        S.delete_tenancy(t)
        flash(f"Tenancy for {name} deleted, with its rent history, payments and deposit.", "ok")
        return back(url_for("property_detail", pid=pid))

    # groups
    @app.route("/admin/groups/add", methods=["POST"])
    @app.route("/admin/groups/<int:oid>/rename", methods=["POST"])
    @login_required
    @owner_required
    def save_group(oid=None):
        return _save_simple(PropertyGroup, oid, "groups")

    @app.route("/admin/groups/<int:oid>/delete", methods=["POST"])
    @login_required
    @owner_required
    def delete_group(oid):
        grp = db.session.get(PropertyGroup, oid) or abort(404)
        Property.query.filter_by(group_id=grp.id).update({"group_id": None})
        Expense.query.filter_by(group_id=grp.id).update({"group_id": None})
        name = grp.name
        db.session.delete(grp)
        db.session.commit()
        flash(f"Group {name} deleted. Its properties and expenses now have no group.", "ok")
        return redirect(url_for("admin_tab", tab="groups"))

    # people
    def _role(v):
        return v if v in ROLE_LABELS else "staff"

    @app.route("/admin/people/add", methods=["POST"])
    @login_required
    @owner_required
    def add_person():
        f = request.form
        role = _role(f.get("role"))
        email = (f.get("email") or "").strip().lower() or None
        pw = f.get("password", "")
        if not f.get("name", "").strip():
            flash("A person needs a name.", "error")
        elif email and User.query.filter(db.func.lower(User.email) == email).first():
            flash("Someone already uses that email.", "error")
        elif role != "staff" and not (email and len(pw) >= 8):
            flash("Owners and accountants sign in, so they need an email and a password of at least 8 characters.",
                  "error")
        else:
            u = User(name=f["name"].strip(), email=email, phone=f.get("phone") or None, role=role)
            if role != "staff":
                u.set_password(pw)
            db.session.add(u)
            db.session.commit()
            flash(f"{u.name} added as {u.role_label}.", "ok")
        return redirect(url_for("admin_tab", tab="people"))

    @app.route("/admin/people/<int:uid>/edit", methods=["POST"])
    @login_required
    @owner_required
    def edit_person(uid):
        u = db.session.get(User, uid) or abort(404)
        f = request.form
        email = (f.get("email") or "").strip().lower() or None
        role = _role(f.get("role", u.role))
        if email and User.query.filter(db.func.lower(User.email) == email, User.id != u.id).first():
            flash("Someone already uses that email.", "error")
        elif u.id == current_user.id and role != "owner":
            flash("You can't change your own type. Ask another owner.", "error")
        elif role != "staff" and (not email or (not u.password_hash and len(f.get("password", "")) < 8)):
            flash("To sign in, this person needs an email and a password (8+ characters).", "error")
        else:
            u.name = f.get("name", "").strip() or u.name
            u.email = email
            u.phone = f.get("phone") or None
            u.role = role
            if f.get("password"):
                if len(f["password"]) < 8:
                    flash("Passwords need at least 8 characters.", "error")
                    db.session.rollback()
                    return redirect(url_for("admin_tab", tab="people"))
                u.set_password(f["password"])
                u.failed_logins, u.locked_until = 0, None
            if role == "staff":
                u.password_hash = None
                Property.query.filter_by(operator_id=u.id).update({"operator_id": None})
            db.session.commit()
            flash(f"{u.name} saved.", "ok")
        return redirect(url_for("admin_tab", tab="people"))

    @app.route("/admin/people/<int:uid>/toggle", methods=["POST"])
    @login_required
    @owner_required
    def toggle_person(uid):
        u = db.session.get(User, uid) or abort(404)
        if u.id == current_user.id:
            flash("You can't deactivate yourself.", "error")
        else:
            u.active = not u.active
            db.session.commit()
            flash(f"{u.name} {'reactivated' if u.active else 'deactivated'}.", "ok")
        return redirect(url_for("admin_tab", tab="people"))

    @app.route("/admin/people/<int:uid>/delete", methods=["POST"])
    @login_required
    @owner_required
    def delete_person(uid):
        u = db.session.get(User, uid) or abort(404)
        used = S.person_in_use(u)
        if u.id == current_user.id:
            flash("You can't delete yourself.", "error")
        elif used:
            flash(f"{u.name} can't be deleted because they appear in {used}. Deactivate them instead.", "error")
        else:
            Property.query.filter_by(operator_id=u.id).update({"operator_id": None})
            name = u.name
            db.session.delete(u)
            db.session.commit()
            flash(f"{name} deleted.", "ok")
        return redirect(url_for("admin_tab", tab="people"))

    # categories and payment methods
    @app.route("/admin/categories/add", methods=["POST"])
    @app.route("/admin/categories/<int:oid>/rename", methods=["POST"])
    @login_required
    @owner_required
    def save_category(oid=None):
        return _save_simple(Category, oid, "categories")

    @app.route("/admin/methods/add", methods=["POST"])
    @app.route("/admin/methods/<int:oid>/rename", methods=["POST"])
    @login_required
    @owner_required
    def save_method(oid=None):
        return _save_simple(PaymentMethod, oid, "methods")

    def _save_simple(model, oid, tab):
        name = request.form.get("name", "").strip()
        obj = db.session.get(model, oid) if oid else model()
        if obj is None:
            abort(404)
        clash = model.query.filter(db.func.lower(model.name) == name.lower(), model.id != (oid or 0)).first()
        if not name or clash:
            flash("Enter a name that isn't already in the list.", "error")
        else:
            obj.name = name
            if model is PaymentMethod:
                obj.counts_as_cash = bool(request.form.get("counts_as_cash"))
            if not oid:
                db.session.add(obj)
            db.session.commit()
            flash(f"{name} saved.", "ok")
        return redirect(url_for("admin_tab", tab=tab))

    SIMPLE = {"categories": (Category, S.category_in_use, "expenses"),
              "methods": (PaymentMethod, S.method_in_use, "payments, expenses or deposits")}

    @app.route("/admin/<tab>/<int:oid>/toggle", methods=["POST"])
    @login_required
    @owner_required
    def toggle_simple(tab, oid):
        model = (SIMPLE.get(tab) or abort(404))[0]
        obj = db.session.get(model, oid) or abort(404)
        obj.active = not obj.active
        db.session.commit()
        flash(f"{obj.name} {'reactivated' if obj.active else 'deactivated'}.", "ok")
        return redirect(url_for("admin_tab", tab=tab))

    @app.route("/admin/<tab>/<int:oid>/delete", methods=["POST"])
    @login_required
    @owner_required
    def delete_simple(tab, oid):
        model, in_use, what = SIMPLE.get(tab) or abort(404)
        obj = db.session.get(model, oid) or abort(404)
        n = in_use(obj)
        if n:
            flash(f"{obj.name} is used by {n} {what}, so it can't be deleted. Deactivate it instead.", "error")
        else:
            name = obj.name
            db.session.delete(obj)
            db.session.commit()
            flash(f"{name} deleted.", "ok")
        return redirect(url_for("admin_tab", tab=tab))

    @app.errorhandler(403)
    def forbidden(e):
        return render_template("error.html", title="Not available",
                               message="Your account can't open this page."), 403

    @app.errorhandler(404)
    def not_found(e):
        return render_template("error.html", title="Not found", message="That page doesn't exist."), 404

    @app.errorhandler(400)
    def bad(e):
        return render_template("error.html", title="Please try again", message=e.description), 400

    return app


def _secret_key(folder):
    path = os.path.join(folder, "secret_key")
    if not os.path.exists(path):
        with open(path, "w") as fh:
            fh.write(secrets.token_hex(32))
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    with open(path) as fh:
        return fh.read().strip()


app = create_app() if os.environ.get("RENTDESK_NO_AUTOAPP") != "1" else None
