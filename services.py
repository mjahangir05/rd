"""Business rules: rent months, status bands, payments, cash in hand and dashboard figures."""
import calendar
from collections import defaultdict
from datetime import date

from sqlalchemy import func

from models import (CashHandover, Category, Deposit, Expense, Payment, PaymentAllocation, PaymentMethod, Property,
                    PropertyGroup, RentCharge, Tenancy, Tenant, User, db)

# Status bands for an unpaid (or part-paid) month, counted in days from its due date.
#   Due soon 0-14 (1st to 15th) · Outstanding 15-29 · Overdue 30-89 · Laggard 90+
BANDS = [("due", "Due soon", 0), ("outstanding", "Outstanding", 15), ("overdue", "Overdue", 30),
         ("laggard", "Laggard", 90)]
STATUS_ORDER = ["paid", "due", "outstanding", "overdue", "laggard"]
STATUS_LABELS = {"paid": "Paid", "advance": "Paid in advance", "due": "Due soon", "outstanding": "Outstanding",
                 "overdue": "Overdue", "laggard": "Laggard"}
MAX_ADVANCE_MONTHS = 24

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


def in_tenancy(tenancy, p):
    if p < period_of(tenancy.start_date):
        return False
    return tenancy.end_date is None or p <= period_of(tenancy.end_date)


# ---------------------------------------------------------------- charges

def ensure_charges(today=None):
    """Create any missing monthly rent up to this month. Runs on page load (no cron)."""
    today = today or date.today()
    current = period_of(today)
    existing = {(t, p) for t, p in db.session.query(RentCharge.tenancy_id, RentCharge.period)}
    created = 0
    for t in Tenancy.query.all():
        p = period_of(t.start_date)
        stop = min(current, period_of(t.end_date)) if t.end_date else current
        while p <= stop:
            if (t.id, p) not in existing:
                db.session.add(RentCharge(tenancy_id=t.id, period=p, amount=t.monthly_rent,
                                          due_date=due_date_for(t, p)))
                created += 1
            p = add_months(p, 1)
    if created:
        db.session.commit()
    return created


def band_for_days(days):
    key, label = BANDS[0][0], BANDS[0][1]
    for k, lbl, start in BANDS:
        if days >= start:
            key, label = k, lbl
    return key, label


def charge_status(c, today=None):
    """Return (key, label, days since due). Calculated, never stored."""
    today = today or date.today()
    if c.is_paid:
        pays = [a.payment.date for a in c.allocations]
        if pays and max(pays) < period_start(c.period):
            return "advance", STATUS_LABELS["advance"], 0
        return "paid", STATUS_LABELS["paid"], 0
    days = (today - c.due_date).days
    key, label = band_for_days(days)
    if c.paid:
        label = f"{label} · part paid"
    return key, label, max(days, 0)


def bucket(key):
    """Status bar bucket: advance counts as paid."""
    return "paid" if key == "advance" else key


def apply_payment(tenancy, amount, paid_on, method, user, reference=None, note=None):
    """Record money received and apply it to the oldest unpaid months first.

    A month not fully covered stays part paid. Money left after every unpaid month pays the
    following months in advance (creating them), up to the tenancy's end date. Anything still
    left over stays on the payment as unallocated credit.
    """
    pay = Payment(tenancy=tenancy, date=paid_on, amount=int(amount), method=method, recorded_by=user,
                  reference=reference or None, note=note or None)
    db.session.add(pay)
    remaining = int(amount)
    for c in sorted(tenancy.charges, key=lambda x: x.period):
        if remaining <= 0:
            break
        bal = c.balance
        if bal > 0:
            take = min(bal, remaining)
            db.session.add(PaymentAllocation(payment=pay, charge=c, amount=take))
            remaining -= take
    if remaining > 0:
        last = max((c.period for c in tenancy.charges), default=None)
        p = add_months(last, 1) if last else period_of(tenancy.start_date)
        for _ in range(MAX_ADVANCE_MONTHS):
            if remaining <= 0 or not in_tenancy(tenancy, p):
                break
            c = RentCharge(tenancy=tenancy, period=p, amount=tenancy.monthly_rent, due_date=due_date_for(tenancy, p))
            db.session.add(c)
            take = min(c.amount, remaining)
            db.session.add(PaymentAllocation(payment=pay, charge=c, amount=take))
            remaining -= take
            p = add_months(p, 1)
    db.session.commit()
    return pay


def undo_payment(pay, today=None):
    """Remove a payment and its allocations. Future months it created, now unpaid, are removed too."""
    tenancy = pay.tenancy
    db.session.delete(pay)
    db.session.flush()
    current = period_of(today or date.today())
    for c in list(tenancy.charges):
        if c.period > current and not c.allocations:
            db.session.delete(c)
    db.session.commit()


def owed_months(tenancy):
    """Unpaid or part-paid months, oldest first: [(period, balance)]."""
    return [(c.period, c.balance) for c in sorted(tenancy.charges, key=lambda x: x.period) if c.balance > 0]


def end_tenancy(tenancy, end_date):
    """Stop future charges. Arrears stay. Unpaid months after the end are removed.

    Returns the months already paid (fully or partly) after the end, to be refunded.
    """
    tenancy.end_date = end_date
    last = period_of(end_date)
    prepaid = []
    for c in list(tenancy.charges):
        if c.period > last:
            if c.allocations:
                prepaid.append(c)
            else:
                db.session.delete(c)
    db.session.commit()
    return prepaid


def prepaid_after_end(tenancy):
    if not tenancy.end_date:
        return []
    last = period_of(tenancy.end_date)
    return [c for c in tenancy.charges if c.period > last and c.allocations]


def paid_in_advance_to(tenancy, today=None):
    current = period_of(today or date.today())
    future = [c.period for c in tenancy.charges if c.is_paid and c.period > current]
    return max(future) if future else None


# ---------------------------------------------------------------- access and filters

def visible_properties(user, include_archived=False, group_id=None):
    q = Property.query
    if not include_archived:
        q = q.filter_by(archived=False)
    if not user.is_owner:
        q = q.filter_by(operator_id=user.id)
    if group_id == "none":
        q = q.filter(Property.group_id.is_(None))
    elif group_id:
        q = q.filter(Property.group_id == int(group_id))
    return q.order_by(Property.name).all()


def can_see_property(user, prop):
    return user.is_owner or prop.operator_id == user.id


def charges_query(user, group_id=None):
    q = RentCharge.query.join(Tenancy).join(Property)
    if not user.is_owner:
        q = q.filter(Property.operator_id == user.id)
    if group_id == "none":
        q = q.filter(Property.group_id.is_(None))
    elif group_id:
        q = q.filter(Property.group_id == int(group_id))
    return q


def expenses_query(user, group_id=None):
    q = Expense.query
    if not user.is_owner:
        mine = {p.group_id for p in visible_properties(user, include_archived=True) if p.group_id}
        q = q.filter(db.or_(Expense.group_id.in_(mine), Expense.recorded_by_id == user.id,
                            Expense.paid_by_id == user.id))
    if group_id == "none":
        q = q.filter(Expense.group_id.is_(None))
    elif group_id:
        q = q.filter(Expense.group_id == int(group_id))
    return q


def vacant_properties(user, today=None):
    return [p for p in visible_properties(user) if p.is_vacant(today)]


def groups():
    return PropertyGroup.query.order_by(PropertyGroup.name).all()


# ---------------------------------------------------------------- cash in hand

def cash_method_ids():
    return [m.id for m in PaymentMethod.query.filter_by(counts_as_cash=True)]


def _sum(col, *filters):
    return db.session.query(func.coalesce(func.sum(col), 0)).filter(*filters).scalar()


def cash_in_hand(operator):
    """Cash rent and cash deposits they recorded, less cash expenses they paid,
    cash deposit refunds they made and cash they handed over."""
    cash = cash_method_ids()
    handed = _sum(CashHandover.amount, CashHandover.operator_id == operator.id)
    if not cash:
        return -handed
    rent = _sum(Payment.amount, Payment.recorded_by_id == operator.id, Payment.method_id.in_(cash))
    dep = _sum(Deposit.amount, Deposit.recorded_by_id == operator.id, Deposit.method_id.in_(cash))
    refunds = _sum(Deposit.refunded_amount, Deposit.refunded_by_id == operator.id,
                   Deposit.refund_method_id.in_(cash))
    exp = _sum(Expense.amount, Expense.paid_by_id == operator.id, Expense.method_id.in_(cash))
    return rent + dep - refunds - exp - handed


def cash_summary(user):
    ops = (User.query.filter_by(role="operator", active=True).order_by(User.name).all()
           if user.is_owner else [user])
    rows = []
    for op in ops:
        last = CashHandover.query.filter_by(operator_id=op.id).order_by(CashHandover.date.desc()).first()
        rows.append({"user": op, "amount": cash_in_hand(op), "last_handover": last})
    return rows


# ---------------------------------------------------------------- dashboard

def status_breakdown(charges, p, as_of):
    """Amounts for the status bar: rent collected for month p, and every open balance up to p by band."""
    out = {k: {"amount": 0, "count": 0} for k in STATUS_ORDER}
    for c in charges:
        if c.period == p and c.paid:
            out["paid"]["amount"] += c.paid
            out["paid"]["count"] += 1 if c.is_paid else 0
        if c.period <= p and c.balance > 0:
            k = charge_status(c, as_of)[0]
            out[k]["amount"] += c.balance
            out[k]["count"] += 1
    total = sum(v["amount"] for v in out.values())
    for k, v in out.items():
        v["pct"] = round(v["amount"] * 100 / total, 2) if total else 0
        v["label"] = STATUS_LABELS[k]
        v["key"] = k
    return [out[k] for k in STATUS_ORDER], total


def dashboard(user, p, today=None, group_id=None):
    today = today or date.today()
    as_of = min(today, period_end(p))
    props = visible_properties(user, group_id=group_id)
    prop_ids = [x.id for x in props]
    all_charges = charges_query(user, group_id).all()
    month = [c for c in all_charges if c.period == p]

    expected = sum(c.amount for c in month)
    collected = sum(min(c.paid, c.amount) for c in month)
    bar, bar_total = status_breakdown(all_charges, p, as_of)
    bands = {b["key"]: b for b in bar}

    attention = []
    for c in all_charges:
        if c.period <= p and c.balance > 0:
            k, label, days = charge_status(c, as_of)
            if k != "due":
                attention.append({"charge": c, "key": k, "label": label, "days": days})
    attention.sort(key=lambda r: -r["days"])
    laggards = {}
    for r in attention:
        if r["key"] == "laggard":
            t = r["charge"].tenancy
            laggards.setdefault(t.id, {"tenancy": t, "amount": 0, "months": 0, "days": 0})
            laggards[t.id]["amount"] += r["charge"].balance
            laggards[t.id]["months"] += 1
            laggards[t.id]["days"] = max(laggards[t.id]["days"], r["days"])

    advance = sum(c.paid for c in all_charges if c.period > period_of(today))

    exp_q = expenses_query(user, group_id)
    month_exp = exp_q.filter(Expense.date >= period_start(p), Expense.date <= period_end(p)).all()
    expenses = sum(e.amount for e in month_exp)

    # Money that reached the owner in month p: bank/UPI rent (by payment date) + cash handovers.
    cash = cash_method_ids()
    pay_q = Payment.query.join(Tenancy).join(Property).filter(
        Payment.date >= period_start(p), Payment.date <= period_end(p))
    if not user.is_owner:
        pay_q = pay_q.filter(Property.operator_id == user.id)
    if group_id:
        pay_q = pay_q.filter(Property.group_id.is_(None) if group_id == "none" else
                             Property.group_id == int(group_id))
    direct = sum(x.amount for x in pay_q.all() if x.method_id not in cash)
    ho_q = CashHandover.query.filter(CashHandover.date >= period_start(p), CashHandover.date <= period_end(p))
    if not user.is_owner:
        ho_q = ho_q.filter(CashHandover.operator_id == user.id)
    handovers = sum(h.amount for h in ho_q.all())

    occupied = sum(1 for x in props if not x.is_vacant(today))
    deposits = (Deposit.query.join(Tenancy).filter(Tenancy.property_id.in_(prop_ids),
                                                    Deposit.refunded_on.is_(None)).all() if prop_ids else [])

    # 12-month chart ending at p
    periods = [add_months(p, -i) for i in range(11, -1, -1)]
    by_period = defaultdict(lambda: [0, 0])
    for c in all_charges:
        by_period[c.period][0] += c.amount
        by_period[c.period][1] += min(c.paid, c.amount)
    exp_by_period = defaultdict(int)
    for e in exp_q.filter(Expense.date >= period_start(periods[0]), Expense.date <= period_end(p)):
        exp_by_period[period_of(e.date)] += e.amount
    chart = {"labels": [period_label(x, short=True) for x in periods],
             "expected": [by_period[x][0] for x in periods],
             "collected": [by_period[x][1] for x in periods],
             "expenses": [exp_by_period[x] for x in periods]}

    fy = fy_start(p)
    rows = []
    for prop in props:
        t = prop.active_tenancy(today)
        pc = [c for c in all_charges if c.tenancy.property_id == prop.id]
        this = next((c for c in pc if c.period == p and (t is None or c.tenancy_id == t.id)), None) or \
            next((c for c in pc if c.period == p), None)
        last_paid = max((a.payment.date for c in pc for a in c.allocations), default=None)
        ytd = sum(min(c.paid, c.amount) for c in pc if fy <= c.period <= p)
        owed = sum(c.balance for c in pc if c.period <= p)
        rows.append({"property": prop, "tenancy": t, "status": charge_status(this, as_of) if this else None,
                     "charge": this, "last_paid": last_paid, "ytd": ytd, "owed": owed})

    group_exp = defaultdict(int)
    for e in exp_q.filter(Expense.date >= period_start(fy), Expense.date <= period_end(p)):
        group_exp[e.group.name if e.group else "General"] += e.amount

    return {
        "expected": expected, "collected": collected, "rate": round(collected * 100 / expected) if expected else 0,
        "paid_count": sum(1 for c in month if c.is_paid), "charge_count": len(month),
        "bar": bar, "bar_total": bar_total, "bands": bands,
        "arrears": sum(c.balance for c in all_charges if c.period <= p),
        "attention": attention, "laggards": sorted(laggards.values(), key=lambda r: -r["amount"]),
        "advance": advance, "expenses": expenses, "net": collected - expenses,
        "direct": direct, "handovers": handovers, "received": direct + handovers,
        "occupied": occupied, "property_count": len(props), "deposits_held": sum(d.amount for d in deposits),
        "chart": chart, "rows": rows, "fy": fy, "group_exp": sorted(group_exp.items()),
    }


# ---------------------------------------------------------------- deletes

def delete_tenancy(t):
    tenant = t.tenant
    db.session.delete(t)
    db.session.flush()
    if not tenant.tenancies:
        db.session.delete(tenant)
    db.session.commit()


def delete_property(prop):
    tenants = [t.tenant for t in prop.tenancies]
    db.session.delete(prop)
    db.session.flush()
    for tenant in tenants:
        if not tenant.tenancies:
            db.session.delete(tenant)
    db.session.commit()


def person_in_use(u):
    """Why a person can't be deleted, or None."""
    checks = [
        (Payment.query.filter_by(recorded_by_id=u.id).count(), "recorded rent payments"),
        (Expense.query.filter(db.or_(Expense.paid_by_id == u.id, Expense.recorded_by_id == u.id)).count(),
         "expenses"),
        (CashHandover.query.filter_by(operator_id=u.id).count(), "cash handovers"),
        (Deposit.query.filter(db.or_(Deposit.recorded_by_id == u.id, Deposit.refunded_by_id == u.id)).count(),
         "deposits"),
    ]
    used = [label for n, label in checks if n]
    return ", ".join(used) if used else None


def category_in_use(cat):
    return Expense.query.filter_by(category_id=cat.id).count()


def method_in_use(m):
    return (Payment.query.filter_by(method_id=m.id).count() + Expense.query.filter_by(method_id=m.id).count()
            + Deposit.query.filter(db.or_(Deposit.method_id == m.id, Deposit.refund_method_id == m.id)).count())
