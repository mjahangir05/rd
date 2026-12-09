"""RentDesk: rent collection, expenses and cash in hand for a small set of rental properties."""
import os
import secrets
from datetime import date, datetime, timedelta, timezone
from functools import wraps

from flask import (Flask, abort, flash, redirect, render_template, request, session, url_for)
from flask_login import (LoginManager, current_user, login_required, login_user, logout_user)
from markupsafe import Markup, escape

import services as S
from models import (CashHandover, Category, Deposit, Expense, PaymentMethod, Property, RentCharge, Tenancy,
                    Tenant, User, db)

MAX_FAILED_LOGINS = 5
LOCKOUT = timedelta(minutes=15)
ADMIN_TABS = [("properties", "Properties"), ("tenants", "Tenants"), ("people", "People"),
              ("categories", "Expense categories"), ("methods", "Payment methods")]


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
        db.create_all()

    def today():
        return app.config["TODAY"] or date.today()

    app.jinja_env.filters.update(money=money, d=fmt_date, ordinal=ordinal, inr=indian_number)
    app.jinja_env.globals.update(period_label=S.period_label, charge_status=S.charge_status,
                                 admin_tabs=ADMIN_TABS)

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
        if current_user.is_authenticated and request.endpoint not in ("static", "login", "logout"):
            S.ensure_charges(today())

    @app.context_processor
    def inject():
        return {"today": today(), "current_period": S.period_of(today())}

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

    def month_nav(p):
        cur = S.period_of(today())
        nxt = S.add_months(p, 1)
        return {"prev": S.add_months(p, -1), "next": nxt if nxt <= cur else None, "label": S.period_label(p)}

    def get_prop(pid):
        prop = db.session.get(Property, pid) or abort(404)
        if not S.can_see_property(current_user, prop):
            abort(403)
        return prop

    def active_methods():
        return PaymentMethod.query.filter_by(active=True).order_by(PaymentMethod.id).all()

    def back(default):
        nxt = request.form.get("next") or ""
        return redirect(nxt if nxt.startswith("/") and not nxt.startswith("//") else default)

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
        m = S.dashboard(current_user, p, today())
        return render_template("dashboard.html", m=m, p=p, nav=month_nav(p), cash=S.cash_summary(current_user),
                               operators=User.query.filter_by(role="operator", active=True).all())

    @app.route("/handover", methods=["POST"])
    @login_required
    def handover():
        op_id = int(request.form.get("operator_id") or current_user.id)
        if not current_user.is_owner and op_id != current_user.id:
            abort(403)
        op = db.session.get(User, op_id) or abort(404)
        amount = parse_amount(request.form.get("amount"))
        d = parse_date(request.form.get("date")) or today()
        if not amount:
            flash("Enter the amount handed over.", "error")
        else:
            db.session.add(CashHandover(operator_id=op.id, date=d, amount=amount,
                                        to=request.form.get("to") or None, note=request.form.get("note") or None))
            db.session.commit()
            flash(Markup(f"Handover of {money(amount)} recorded for {escape(op.name)}."), "ok")
        return back(url_for("dashboard"))

    # ------------------------------------------------------------ rent
    @app.route("/rent")
    @login_required
    def rent():
        p = selected_period()
        status = request.args.get("status", "all")
        op = request.args.get("operator", "")
        q = S.charges_query(current_user).filter(RentCharge.period == p)
        if current_user.is_owner and op.isdigit():
            q = q.filter(Property.operator_id == int(op))
        rows = []
        for c in q.order_by(Property.name).all():
            st = S.charge_status(c, today())
            rows.append({"c": c, "st": st})
        counts = {"all": len(rows)}
        for k in ("paid", "due", "overdue"):
            counts[k] = sum(1 for r in rows if r["st"][0] == k or (k == "paid" and r["st"][0] == "advance"))
        if status in ("paid", "due", "overdue"):
            rows = [r for r in rows if r["st"][0] == status or (status == "paid" and r["st"][0] == "advance")]
        earlier = []
        for c in S.charges_query(current_user).filter(RentCharge.period < p, RentCharge.paid_on.is_(None)) \
                .order_by(RentCharge.period).all():
            earlier.append({"c": c, "st": S.charge_status(c, today())})
        return render_template("rent.html", rows=rows, earlier=earlier, p=p, nav=month_nav(p), status=status,
                               counts=counts, op=op, methods=active_methods(),
                               operators=User.query.filter_by(role="operator").order_by(User.name).all())

    @app.route("/rent/<int:cid>/pay", methods=["POST"])
    @login_required
    def pay(cid):
        c = db.session.get(RentCharge, cid) or abort(404)
        if not S.can_see_property(current_user, c.tenancy.property):
            abort(403)
        method = db.session.get(PaymentMethod, int(request.form.get("method_id") or 0))
        paid_on = parse_date(request.form.get("paid_on")) or today()
        months = int(request.form.get("months") or 1)
        if months not in (1, 2, 3, 6, 12):
            months = 1
        if not method:
            flash("Choose how the rent was paid.", "error")
            return back(url_for("rent", month=c.period))
        paid = S.mark_paid(c, paid_on, method, months, current_user, request.form.get("note"))
        if paid:
            total = sum(x.amount for x in paid)
            span = S.period_label(paid[0].period, True)
            if len(paid) > 1:
                span += " to " + S.period_label(paid[-1].period, True)
            flash(Markup(f"{escape(c.tenancy.tenant.name)}: {span} marked paid, {money(total)}."), "ok")
        return back(url_for("rent", month=c.period))

    @app.route("/rent/<int:cid>/undo", methods=["POST"])
    @login_required
    def undo(cid):
        c = db.session.get(RentCharge, cid) or abort(404)
        if not S.can_see_property(current_user, c.tenancy.property):
            abort(403)
        S.undo_payment(c)
        flash(f"Payment for {S.period_label(c.period)} undone.", "ok")
        return back(url_for("rent", month=c.period))

    # ------------------------------------------------------------ property detail
    @app.route("/property/<int:pid>")
    @login_required
    def property_detail(pid):
        prop = get_prop(pid)
        t = prop.active_tenancy(today())
        charges = (RentCharge.query.join(Tenancy).filter(Tenancy.property_id == prop.id)
                   .order_by(RentCharge.period.desc()).all())
        p = S.period_of(today())
        fy = S.fy_start(p)
        expenses = Expense.query.filter_by(property_id=prop.id).order_by(Expense.date.desc()).all()
        arrears = sum(c.amount for c in charges if S.charge_status(c, today())[0] == "overdue")
        past = [x for x in prop.tenancies if x is not t]
        refundable = [d for d in (x.deposit for x in prop.tenancies) if d and not d.refunded_on]
        prepaid = []
        for x in past:
            prepaid += S.prepaid_after_end(x)
        return render_template(
            "property_detail.html", prop=prop, t=t, charges=charges, expenses=expenses, arrears=arrears,
            ytd=sum(c.amount for c in charges if c.paid_on and fy <= c.period <= p),
            ytd_exp=sum(e.amount for e in expenses if e.date >= S.period_start(fy)),
            advance_to=S.paid_in_advance_to(t, today()) if t else None, past=past, refundable=refundable,
            prepaid=prepaid, methods=active_methods())

    @app.route("/tenancy/<int:tid>/end", methods=["POST"])
    @login_required
    def end_tenancy(tid):
        t = db.session.get(Tenancy, tid) or abort(404)
        if not S.can_see_property(current_user, t.property):
            abort(403)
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
        dep.refund_method = db.session.get(PaymentMethod, int(request.form.get("method_id") or 0))
        dep.refunded_by_id = current_user.id
        db.session.commit()
        flash(Markup(f"Deposit refund of {money(refunded)} recorded."), "ok")
        return back(url_for("property_detail", pid=dep.tenancy.property_id))

    @app.route("/tenancy/<int:tid>/deposit", methods=["POST"])
    @login_required
    def add_deposit(tid):
        t = db.session.get(Tenancy, tid) or abort(404)
        if not S.can_see_property(current_user, t.property):
            abort(403)
        amount = parse_amount(request.form.get("amount"))
        if t.deposit or not amount:
            flash("Enter a deposit amount.", "error")
        else:
            _add_deposit(t, amount, request.form)
            db.session.commit()
            flash(Markup(f"Deposit of {money(amount)} recorded."), "ok")
        return back(url_for("property_detail", pid=t.property_id))

    def _add_deposit(t, amount, form):
        db.session.add(Deposit(tenancy=t, amount=amount,
                               received_on=parse_date(form.get("dep_received_on") or form.get("received_on"))
                               or t.start_date,
                               method_id=int(form.get("dep_method_id") or form.get("method_id") or 0) or None,
                               recorded_by_id=current_user.id,
                               note=form.get("dep_note") or form.get("note") or None))

    # ------------------------------------------------------------ expenses
    @app.route("/expenses")
    @login_required
    def expenses():
        p = selected_period()
        cat = request.args.get("category", "")
        prop = request.args.get("property", "")
        q = S.expenses_query(current_user).filter(Expense.date >= S.period_start(p),
                                                  Expense.date <= S.period_end(p))
        if cat.isdigit():
            q = q.filter(Expense.category_id == int(cat))
        if prop == "general":
            q = q.filter(Expense.property_id.is_(None))
        elif prop.isdigit():
            q = q.filter(Expense.property_id == int(prop))
        rows = q.order_by(Expense.date.desc(), Expense.id.desc()).all()
        payers = User.query.filter(User.active.is_(True)).order_by(User.role, User.name).all()
        return render_template("expenses.html", rows=rows, total=sum(e.amount for e in rows), p=p,
                               nav=month_nav(p), cat=cat, prop=prop,
                               categories=Category.query.filter_by(active=True).order_by(Category.name).all(),
                               all_categories=Category.query.order_by(Category.name).all(),
                               properties=S.visible_properties(current_user), methods=active_methods(),
                               payers=payers)

    @app.route("/expenses/add", methods=["POST"])
    @login_required
    def add_expense():
        f = request.form
        amount = parse_amount(f.get("amount"))
        d = parse_date(f.get("date"))
        cat = db.session.get(Category, int(f.get("category_id") or 0))
        prop_id = int(f.get("property_id") or 0) or None
        if prop_id:
            get_prop(prop_id)
        if not (amount and d and cat):
            flash("Date, category and amount are needed.", "error")
            return back(url_for("expenses"))
        db.session.add(Expense(date=d, amount=amount, category=cat, description=f.get("description") or None,
                               property_id=prop_id, method_id=int(f.get("method_id") or 0) or None,
                               paid_by_id=int(f.get("paid_by_id") or 0) or None, recorded_by_id=current_user.id))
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
        flash("Expense removed.", "ok")
        return back(url_for("expenses"))

    # ------------------------------------------------------------ admin
    @app.route("/admin")
    @login_required
    def admin():
        return redirect(url_for("admin_tab", tab="properties" if current_user.is_owner else "tenants"))

    @app.route("/admin/<tab>")
    @login_required
    def admin_tab(tab):
        if tab not in dict(ADMIN_TABS):
            abort(404)
        if tab != "tenants" and not current_user.is_owner:
            abort(403)
        ctx = {"tab": tab, "methods": active_methods()}
        if tab == "properties":
            ctx["properties"] = Property.query.order_by(Property.archived, Property.name).all()
            ctx["operators"] = User.query.filter_by(role="operator", active=True).order_by(User.name).all()
        elif tab == "tenants":
            show = request.args.get("show", "current")
            props = S.visible_properties(current_user, include_archived=True)
            ts = (Tenancy.query.filter(Tenancy.property_id.in_([x.id for x in props]))
                  .order_by(Tenancy.start_date.desc()).all())
            ctx["tenancies"] = [t for t in ts if t.is_current(today()) == (show == "current")]
            ctx["show"] = show
            ctx["vacant"] = S.vacant_properties(current_user, today())
            ctx["preselect"] = request.args.get("property", "")
            statuses = {}
            for t in ctx["tenancies"]:
                cur = next((c for c in t.charges if c.period == S.period_of(today())), None)
                late = [c for c in t.charges if S.charge_status(c, today())[0] == "overdue"]
                statuses[t.id] = ("overdue", "Overdue") if late else \
                    (S.charge_status(cur, today())[:2] if cur else None)
            ctx["statuses"] = statuses
        elif tab == "people":
            ctx["people"] = User.query.order_by(User.active.desc(), User.role, User.name).all()
        elif tab == "categories":
            ctx["categories"] = Category.query.order_by(Category.active.desc(), Category.name).all()
        elif tab == "methods":
            ctx["all_methods"] = PaymentMethod.query.order_by(PaymentMethod.active.desc(), PaymentMethod.id).all()
        return render_template(f"admin/{tab}.html", **ctx)

    # properties
    def _property_from_form(prop, f):
        prop.name = f.get("name", "").strip()
        prop.address = f.get("address") or None
        prop.city = f.get("city") or None
        prop.country = f.get("country") or "India"
        prop.operator_id = int(f.get("operator_id") or 0) or None
        prop.notes = f.get("notes") or None
        return bool(prop.name)

    @app.route("/admin/properties/add", methods=["POST"])
    @login_required
    @owner_required
    def add_property():
        prop = Property()
        if not _property_from_form(prop, request.form):
            flash("A property needs a name.", "error")
        else:
            db.session.add(prop)
            db.session.commit()
            flash(f"{prop.name} added. It is vacant until you add a tenant.", "ok")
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

    # tenants
    @app.route("/admin/tenants/add", methods=["POST"])
    @login_required
    def add_tenant():
        f = request.form
        prop = get_prop(int(f.get("property_id") or 0))
        name = f.get("name", "").strip()
        rent_amt = parse_amount(f.get("monthly_rent"))
        start = parse_date(f.get("start_date"))
        end = parse_date(f.get("end_date"))
        due_day = int(f.get("due_day") or 1)
        errors = []
        if not name:
            errors.append("tenant name")
        if not rent_amt:
            errors.append("monthly rent")
        if not start:
            errors.append("start date")
        if errors:
            flash("Please add the " + ", ".join(errors) + ".", "error")
        elif not prop.is_vacant(today()) or prop.archived:
            flash(f"{prop.name} already has a tenant. End that tenancy first.", "error")
        elif end and end < start:
            flash("The end date must be after the start date.", "error")
        elif not 1 <= due_day <= 28:
            flash("Due day must be between 1 and 28.", "error")
        else:
            tenant = Tenant(name=name, phone=f.get("phone") or None, email=f.get("email") or None,
                            id_note=f.get("id_note") or None)
            t = Tenancy(property=prop, tenant=tenant, monthly_rent=rent_amt, due_day=due_day,
                        start_date=start, end_date=end)
            db.session.add_all([tenant, t])
            dep = parse_amount(f.get("dep_amount"))
            if dep:
                _add_deposit(t, dep, f)
            db.session.commit()
            S.ensure_charges(today())
            flash(f"{name} added to {prop.name}. Rent is charged from {S.period_label(S.period_of(start))}.",
                  "ok")
            return redirect(url_for("admin_tab", tab="tenants"))
        return redirect(url_for("admin_tab", tab="tenants", property=prop.id) + "#add")

    @app.route("/admin/tenancies/<int:tid>/edit", methods=["POST"])
    @login_required
    def edit_tenancy(tid):
        t = db.session.get(Tenancy, tid) or abort(404)
        if not S.can_see_property(current_user, t.property):
            abort(403)
        f = request.form
        t.tenant.name = f.get("name", "").strip() or t.tenant.name
        t.tenant.phone = f.get("phone") or None
        t.tenant.email = f.get("email") or None
        t.tenant.id_note = f.get("id_note") or None
        new_rent = parse_amount(f.get("monthly_rent"))
        if new_rent and new_rent != t.monthly_rent:
            t.monthly_rent = new_rent  # existing months keep their amount; new months use the new rent
        due = int(f.get("due_day") or t.due_day)
        if 1 <= due <= 28:
            t.due_day = due
        end = parse_date(f.get("end_date"))
        if end and end < t.start_date:
            db.session.rollback()
            flash("The end date must be after the start date.", "error")
            return back(url_for("admin_tab", tab="tenants"))
        db.session.commit()
        if (end or None) != t.end_date:
            if end:
                S.end_tenancy(t, end)
            else:
                t.end_date = None
                db.session.commit()
        flash(f"{t.tenant.name} saved.", "ok")
        return back(url_for("admin_tab", tab="tenants"))

    # people
    @app.route("/admin/people/add", methods=["POST"])
    @login_required
    @owner_required
    def add_person():
        f = request.form
        role = f.get("role") if f.get("role") in ("operator", "payer", "owner") else "payer"
        email = (f.get("email") or "").strip().lower() or None
        if not f.get("name", "").strip():
            flash("A person needs a name.", "error")
        elif email and User.query.filter(db.func.lower(User.email) == email).first():
            flash("Someone already uses that email.", "error")
        elif role != "payer" and not (email and len(f.get("password", "")) >= 8):
            flash("People who sign in need an email and a password of at least 8 characters.", "error")
        else:
            u = User(name=f["name"].strip(), email=email, phone=f.get("phone") or None, role=role)
            if role != "payer":
                u.set_password(f["password"])
            db.session.add(u)
            db.session.commit()
            flash(f"{u.name} added.", "ok")
        return redirect(url_for("admin_tab", tab="people"))

    @app.route("/admin/people/<int:uid>/edit", methods=["POST"])
    @login_required
    @owner_required
    def edit_person(uid):
        u = db.session.get(User, uid) or abort(404)
        f = request.form
        email = (f.get("email") or "").strip().lower() or None
        clash = email and User.query.filter(db.func.lower(User.email) == email, User.id != u.id).first()
        if clash:
            flash("Someone already uses that email.", "error")
        else:
            u.name = f.get("name", "").strip() or u.name
            u.email = email if u.role != "owner" else (email or u.email)
            u.phone = f.get("phone") or None
            db.session.commit()
            flash(f"{u.name} saved.", "ok")
        return redirect(url_for("admin_tab", tab="people"))

    @app.route("/admin/people/<int:uid>/password", methods=["POST"])
    @login_required
    @owner_required
    def reset_password(uid):
        u = db.session.get(User, uid) or abort(404)
        pw = request.form.get("password", "")
        if len(pw) < 8:
            flash("Passwords need at least 8 characters.", "error")
        elif not u.email:
            flash("Add an email for this person first.", "error")
        else:
            u.set_password(pw)
            if u.role == "payer":
                u.role = "operator"
            u.failed_logins = 0
            u.locked_until = None
            db.session.commit()
            flash(f"Password set for {u.name}. Share it with them privately.", "ok")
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

    @app.route("/admin/<tab>/<int:oid>/toggle", methods=["POST"])
    @login_required
    @owner_required
    def toggle_simple(tab, oid):
        model = {"categories": Category, "methods": PaymentMethod}.get(tab) or abort(404)
        obj = db.session.get(model, oid) or abort(404)
        obj.active = not obj.active
        db.session.commit()
        flash(f"{obj.name} {'reactivated' if obj.active else 'deactivated'}.", "ok")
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
        os.chmod(path, 0o600)
    with open(path) as fh:
        return fh.read().strip()


app = create_app() if os.environ.get("RENTDESK_NO_AUTOAPP") != "1" else None
