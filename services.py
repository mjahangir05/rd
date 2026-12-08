"""Business rules: rent charges, status, advance payments, cash in hand and dashboard figures."""
import calendar
from collections import defaultdict
from datetime import date

from sqlalchemy import func

from models import (CashHandover, Deposit, Expense, PaymentMethod, Property, RentCharge, Tenancy, User, db)

# ---------------------------------------------------------------- months

def period_of(d):
    return f"{d.year:04d}-{d.month:02d}"


def parse_period(p):
    y, m = p.split("-")
    return int(y), int(m)


def add_months(p, n):
    y, m = parse_period(p)
    idx = y * 12 + (m - 1) + n
    return f"{idx // 12:04d}-{idx % 12 + 1:02d}"


def period_start(p):
    y, m = parse_period(p)
    return date(y, m, 1)


def period_end(p):
    y, m = parse_period(p)
    return date(y, m, calendar.monthrange(y, m)[1])


def period_label(p, short=False):
    y, m = parse_period(p)
    return f"{calendar.month_abbr[m] if short else calendar.month_name[m]} {y}"


def valid_period(p):
    try:
        y, m = parse_period(p)
        return 2000 <= y <= 2100 and 1 <= m <= 12
    except (ValueError, AttributeError):
        return False


def fy_start(p):
    """Indian financial year (April to March) that contains period p."""
    y, m = parse_period(p)
    return f"{y if m >= 4 else y - 1:04d}-04"


def due_date_for(tenancy, p):
    y, m = parse_period(p)
    return date(y, m, min(tenancy.due_day, calendar.monthrange(y, m)[1]))


def tenancy_last_period(tenancy):
    return period_of(tenancy.end_date) if tenancy.end_date else None


def in_tenancy(tenancy, p):
    if p < period_of(tenancy.start_date):
        return False
    last = tenancy_last_period(tenancy)
    return last is None or p <= last


# ---------------------------------------------------------------- charges

def ensure_charges(today=None):
    """Create any missing monthly rent charges up to this month. Runs on page load (no cron)."""
    today = today or date.today()
    current = period_of(today)
    existing = {(t, p) for t, p in db.session.query(RentCharge.tenancy_id, RentCharge.period)}
    created = 0
    for t in Tenancy.query.all():
        p = period_of(t.start_date)
        last = tenancy_last_period(t)
        stop = min(current, last) if last else current
        while p <= stop:
            if (t.id, p) not in existing:
                db.session.add(RentCharge(tenancy_id=t.id, period=p, amount=t.monthly_rent,
                                          due_date=due_date_for(t, p)))
                created += 1
            p = add_months(p, 1)
    if created:
        db.session.commit()
    return created


def charge_status(c, today=None):
    """Return (key, label, days_late). Status is calculated, never stored."""
    today = today or date.today()
    if c.paid_on:
        if c.advance:
            return "advance", "Paid in advance", 0
        return "paid", "Paid", 0
    if today > c.due_date:
        days = (today - c.due_date).days
        return "overdue", "Overdue", days
    return "due", "Due", 0


def mark_paid(charge, paid_on, method, months, user, note=None):
    """Mark a charge paid. months > 1 also creates and pays the following months (advance rent).

    Returns the list of charges paid. Months after a tenancy's end date are not created.
    """
    t = charge.tenancy
    paid = []
    for i in range(max(1, int(months))):
        p = add_months(charge.period, i)
        if not in_tenancy(t, p):
            break
        c = charge if i == 0 else RentCharge.query.filter_by(tenancy_id=t.id, period=p).first()
        if c is None:
            c = RentCharge(tenancy_id=t.id, period=p, amount=t.monthly_rent, due_date=due_date_for(t, p))
            db.session.add(c)
        if c.paid_on:
            continue
        c.paid_on = paid_on
        c.method = method
        c.recorded_by = user
        c.note = note or None
        c.advance = i > 0 and paid_on < period_start(p)
        paid.append(c)
    db.session.commit()
    return paid


def undo_payment(charge):
    charge.paid_on = None
    charge.method = None
    charge.recorded_by = None
    charge.advance = False
    charge.note = None
    db.session.commit()


def end_tenancy(tenancy, end_date):
    """Stop future charges. Arrears stay. Unpaid charges after the end month are removed.

    Returns the charges already paid for months after the end (to be refunded).
    """
    tenancy.end_date = end_date
    last = period_of(end_date)
    prepaid = []
    for c in list(tenancy.charges):
        if c.period > last:
            if c.paid_on:
                prepaid.append(c)
            else:
                db.session.delete(c)
    db.session.commit()
    return prepaid


def prepaid_after_end(tenancy):
    if not tenancy.end_date:
        return []
    last = period_of(tenancy.end_date)
    return [c for c in tenancy.charges if c.period > last and c.paid_on]


def paid_in_advance_to(tenancy, today=None):
    """Latest future month already paid, if any (for "Paid in advance to Feb 2027")."""
    current = period_of(today or date.today())
    future = [c.period for c in tenancy.charges if c.paid_on and c.period > current]
    return max(future) if future else None


# ---------------------------------------------------------------- access

def visible_properties(user, include_archived=False):
    q = Property.query
    if not include_archived:
        q = q.filter_by(archived=False)
    if not user.is_owner:
        q = q.filter_by(operator_id=user.id)
    return q.order_by(Property.name).all()


def can_see_property(user, prop):
    return user.is_owner or prop.operator_id == user.id


def charges_query(user):
    q = RentCharge.query.join(Tenancy).join(Property)
    if not user.is_owner:
        q = q.filter(Property.operator_id == user.id)
    return q


def expenses_query(user):
    q = Expense.query
    if not user.is_owner:
        mine = [p.id for p in visible_properties(user, include_archived=True)]
        q = q.filter(db.or_(Expense.property_id.in_(mine), Expense.recorded_by_id == user.id,
                            Expense.paid_by_id == user.id))
    return q


def vacant_properties(user, today=None):
    return [p for p in visible_properties(user) if p.is_vacant(today)]


# ---------------------------------------------------------------- cash in hand

def cash_method_ids():
    return [m.id for m in PaymentMethod.query.filter_by(counts_as_cash=True)]


def cash_in_hand(operator):
    """Cash rent and cash deposits they recorded, less cash expenses they paid,
    cash deposit refunds they made and handovers."""
    cash = cash_method_ids()
    if not cash:
        rent = dep = exp = refunds = 0
    else:
        rent = db.session.query(func.coalesce(func.sum(RentCharge.amount), 0)).filter(
            RentCharge.recorded_by_id == operator.id, RentCharge.paid_on.isnot(None),
            RentCharge.method_id.in_(cash)).scalar()
        dep = db.session.query(func.coalesce(func.sum(Deposit.amount), 0)).filter(
            Deposit.recorded_by_id == operator.id, Deposit.method_id.in_(cash)).scalar()
        refunds = db.session.query(func.coalesce(func.sum(Deposit.refunded_amount), 0)).filter(
            Deposit.refunded_by_id == operator.id, Deposit.refund_method_id.in_(cash)).scalar()
        exp = db.session.query(func.coalesce(func.sum(Expense.amount), 0)).filter(
            Expense.paid_by_id == operator.id, Expense.method_id.in_(cash)).scalar()
    handed = db.session.query(func.coalesce(func.sum(CashHandover.amount), 0)).filter(
        CashHandover.operator_id == operator.id).scalar()
    return rent + dep - refunds - exp - handed


def cash_summary(user):
    """Per-operator cash rows the user may see (owner: all operators; operator: self)."""
    if user.is_owner:
        ops = User.query.filter_by(role="operator", active=True).order_by(User.name).all()
    else:
        ops = [user]
    rows = []
    for op in ops:
        last = CashHandover.query.filter_by(operator_id=op.id).order_by(CashHandover.date.desc()).first()
        rows.append({"user": op, "amount": cash_in_hand(op), "last_handover": last.date if last else None})
    return rows


# ---------------------------------------------------------------- dashboard

def dashboard(user, p, today=None):
    today = today or date.today()
    props = visible_properties(user)
    prop_ids = [x.id for x in props]
    all_charges = charges_query(user).all()
    month = [c for c in all_charges if c.period == p]

    expected = sum(c.amount for c in month)
    collected = sum(c.amount for c in month if c.paid_on)
    statuses = [(c, charge_status(c, today)) for c in month]
    overdue_m = [c for c, s in statuses if s[0] == "overdue"]
    due_soon = [c for c, s in statuses if s[0] == "due"]

    overdue_all = []
    for c in all_charges:
        k, _, days = charge_status(c, today)
        if k == "overdue":
            overdue_all.append({"charge": c, "days": days})
    overdue_all.sort(key=lambda r: -r["days"])

    advance = sum(c.amount for c in all_charges if c.paid_on and c.period > period_of(today))

    exp_q = expenses_query(user)
    month_exp = [e for e in exp_q.filter(Expense.date >= period_start(p), Expense.date <= period_end(p))]
    expenses = sum(e.amount for e in month_exp)

    occupied = sum(1 for x in props if not x.is_vacant(today))
    deposits = Deposit.query.join(Tenancy).filter(Tenancy.property_id.in_(prop_ids),
                                                    Deposit.refunded_on.is_(None)).all() if prop_ids else []

    # 12-month chart ending at p
    periods = [add_months(p, -i) for i in range(11, -1, -1)]
    by_period = defaultdict(lambda: [0, 0])
    for c in all_charges:
        by_period[c.period][0] += c.amount
        if c.paid_on:
            by_period[c.period][1] += c.amount
    exp_by_period = defaultdict(int)
    for e in exp_q.filter(Expense.date >= period_start(periods[0]), Expense.date <= period_end(p)):
        exp_by_period[period_of(e.date)] += e.amount
    chart = {
        "labels": [period_label(x, short=True) for x in periods],
        "expected": [by_period[x][0] for x in periods],
        "collected": [by_period[x][1] for x in periods],
        "expenses": [exp_by_period[x] for x in periods],
    }

    # by-property table (financial year to date, April to March)
    fy = fy_start(p)
    rows = []
    for prop in props:
        t = prop.active_tenancy(today)
        pc = [c for c in all_charges if c.tenancy.property_id == prop.id]
        this = next((c for c in pc if c.period == p and (t is None or c.tenancy_id == t.id)), None)
        if this is None:
            this = next((c for c in pc if c.period == p), None)
        last_paid = max((c.paid_on for c in pc if c.paid_on), default=None)
        ytd = sum(c.amount for c in pc if c.paid_on and fy <= c.period <= p)
        ytd_exp = db.session.query(func.coalesce(func.sum(Expense.amount), 0)).filter(
            Expense.property_id == prop.id, Expense.date >= period_start(fy),
            Expense.date <= period_end(p)).scalar()
        rows.append({"property": prop, "tenancy": t,
                     "status": charge_status(this, today) if this else None, "charge": this,
                     "last_paid": last_paid, "ytd": ytd, "ytd_exp": ytd_exp})

    return {
        "expected": expected, "collected": collected, "outstanding": expected - collected,
        "rate": round(collected * 100 / expected) if expected else 0,
        "paid_count": sum(1 for c in month if c.paid_on), "charge_count": len(month),
        "due_soon": len(due_soon), "overdue_count": len(overdue_m),
        "overdue_amount": sum(c.amount for c in overdue_m),
        "arrears": sum(r["charge"].amount for r in overdue_all),
        "advance": advance, "expenses": expenses, "net": collected - expenses,
        "occupied": occupied, "property_count": len(props),
        "deposits_held": sum(d.amount for d in deposits),
        "overdue_list": overdue_all, "chart": chart, "rows": rows, "fy": fy,
    }
