"""Set up RentDesk.

    python seed.py --owner-email you@example.com --owner-name "Your name"
        Creates the tables, the standard lists (categories, payment methods) and your owner login.
        You'll be asked for a password.

    python seed.py --demo
        Same, plus made-up properties, tenants, payments and expenses to try the app with.
        Demo logins: owner@example.com / owner-demo-1, menon@example.com / accountant-demo-1
"""
import argparse
import getpass
import random
import sys
from datetime import date, timedelta

from app import create_app
from models import (CashHandover, Category, Deposit, Expense, PaymentMethod, Property, PropertyGroup, Tenancy,
                    Tenant, User, db)
import services as S

CATEGORIES = ["Maintenance", "Utility bill", "Property tax", "Society fees", "Accountant fee", "Travel",
              "Bank charges", "Other"]
METHODS = [("Cash", True), ("Bank", False), ("UPI", False)]


def seed_lists():
    for name in CATEGORIES:
        if not Category.query.filter_by(name=name).first():
            db.session.add(Category(name=name))
    for name, cash in METHODS:
        if not PaymentMethod.query.filter_by(name=name).first():
            db.session.add(PaymentMethod(name=name, counts_as_cash=cash))
    db.session.commit()


def make_user(name, email, password, role):
    u = User.query.filter_by(email=email).first() if email else None
    if u is None:
        u = User(name=name, email=email, role=role)
        db.session.add(u)
    u.name, u.role, u.active = name, role, True
    if password:
        u.set_password(password)
    db.session.commit()
    return u


def seed_demo(today):
    rnd = random.Random(7)
    owner = make_user("Owner", "owner@example.com", "owner-demo-1", "owner")
    menon = make_user("S. Menon", "menon@example.com", "accountant-demo-1", "operator")
    nair = make_user("P. Nair", "nair@example.com", "accountant-demo-2", "operator")
    caretaker = make_user("Ravi (caretaker)", None, None, "staff")
    m = {x.name: x for x in PaymentMethod.query}
    c = {x.name: x for x in Category.query}
    grp = {}
    for name in ("Pune", "Kochi", "Goa"):
        grp[name] = PropertyGroup(name=name)
        db.session.add(grp[name])

    # name, group, accountant, (tenant, rent, due day, start months ago)
    props = [
        ("Flat 2B, Kalyani Nagar", "Pune", menon, ("R. Sharma", 22000, 1, -20)),
        ("Flat 1A, Kalyani Nagar", "Pune", menon, ("S. Iyer", 20000, 1, -14)),
        ("Villa 7, Candolim", "Goa", nair, ("M. D'Souza", 45000, 10, -30)),
        ("Shop 4, MG Road", "Kochi", nair, ("A. Khan", 18000, 1, -9)),
        ("Flat 6, Panampilly Nagar", "Kochi", nair, None),
        ("Flat 3C, Baner", "Pune", menon, ("K. Patil", 24000, 1, -5)),
        ("Studio 12, Aundh", "Pune", menon, ("N. Joshi", 15000, 1, -26)),
        ("Flat 9, Fort Kochi", "Kochi", nair, ("T. Mathew", 21000, 1, -18)),
    ]
    p0 = S.period_of(today)
    for name, g, op, ten in props:
        prop = Property(name=name, group=grp[g], city=g, address=name.split(", ")[-1], operator=op)
        db.session.add(prop)
        if ten:
            tname, rent, due, months_ago = ten
            start = S.period_start(S.add_months(p0, months_ago))
            t = Tenancy(property=prop, tenant=Tenant(name=tname, phone=f"+91 9{rnd.randint(100000000, 999999999)}"),
                        monthly_rent=rent, due_day=due, start_date=start)
            db.session.add(t)
            if rnd.random() < 0.8:
                db.session.add(Deposit(tenancy=t, amount=rent * 2, received_on=start,
                                       method=m["Bank"] if rnd.random() < 0.6 else m["Cash"], recorded_by_id=op.id))
    vac = Property.query.filter_by(name="Flat 6, Panampilly Nagar").first()
    old = Tenancy(property=vac, tenant=Tenant(name="J. Varghese"), monthly_rent=16000, due_day=1,
                  start_date=S.period_start(S.add_months(p0, -16)), end_date=S.period_end(S.add_months(p0, -2)))
    db.session.add(old)
    db.session.add(Deposit(tenancy=old, amount=32000, received_on=old.start_date, method=m["Bank"],
                           recorded_by_id=nair.id, refunded_on=old.end_date + timedelta(days=5), refunded_amount=28000,
                           deductions=4000, deduction_note="Repainting", refund_method=m["Bank"],
                           refunded_by_id=nair.id))
    db.session.commit()
    S.ensure_charges(today)

    # Months each tenant still owes (left unpaid), to show every status band.
    unpaid = {"R. Sharma": 1,    # this month (due soon) + last month part paid (outstanding/overdue)
              "A. Khan": 5,      # 90+ days: a laggard
              "M. D'Souza": 1,   # due on the 10th: due soon
              "K. Patil": 0, "S. Iyer": 0, "T. Mathew": 0, "N. Joshi": 0, "J. Varghese": 0}
    for t in Tenancy.query.all():
        name = t.tenant.name
        op = t.property.operator
        months = sorted(t.charges, key=lambda x: x.period)
        keep = unpaid.get(name, 0)
        to_pay = months[:len(months) - keep] if keep else months
        for ch in to_pay:
            if ch.period == p0 and name in ("K. Patil",):
                continue
            method = rnd.choice([m["Cash"], m["Bank"], m["UPI"], m["UPI"]])
            day = min(ch.due_date + timedelta(days=rnd.randint(0, 6)), today)
            S.apply_payment(t, ch.amount, day, method, op, reference=None if method.counts_as_cash else
                            f"UPI{rnd.randint(10**8, 10**9)}")
    # part payments and advance rent
    sharma = Tenancy.query.join(Tenant).filter(Tenant.name == "R. Sharma").first()
    S.apply_payment(sharma, 12000, today - timedelta(days=3), m["Cash"], menon, note="Part payment")
    patil = Tenancy.query.join(Tenant).filter(Tenant.name == "K. Patil").first()
    S.apply_payment(patil, 15000, today - timedelta(days=2), m["UPI"], menon, reference="UPI552301",
                    note="Rest promised by the 20th")
    joshi = Tenancy.query.join(Tenant).filter(Tenant.name == "N. Joshi").first()
    S.apply_payment(joshi, 30000, today - timedelta(days=4), m["Bank"], menon, reference="NEFT 88213",
                    note="Two months ahead")
    khan = Tenancy.query.join(Tenant).filter(Tenant.name == "A. Khan").first()
    S.apply_payment(khan, 10000, S.period_start(S.add_months(p0, -3)) + timedelta(days=12), m["Cash"], nair,
                    note="Part payment")

    # expenses over the last 12 months, by group
    expense_types = [("Maintenance", "Plumbing repair", "Suresh Plumbing", 3000, 12000),
                     ("Utility bill", "Electricity", "MSEB", 1500, 6500),
                     ("Society fees", "Maintenance charges", "Housing society", 2000, 4500),
                     ("Maintenance", "Painting", "Colour Works", 8000, 25000)]
    groups_ops = [(grp["Pune"], menon), (grp["Kochi"], nair), (grp["Goa"], nair)]
    for i in range(12):
        p = S.add_months(p0, -i)
        start = S.period_start(p)
        last_day = min(S.period_end(p), today)
        for _ in range(rnd.randint(3, 6)):
            cat, desc, to, lo, hi = rnd.choice(expense_types)
            g, op = rnd.choice(groups_ops)
            d = start + timedelta(days=rnd.randint(0, (last_day - start).days))
            payer = rnd.choice([op, op, caretaker])
            db.session.add(Expense(date=d, category=c[cat], amount=rnd.randrange(lo, hi, 100), description=desc,
                                   paid_to=to, group=g, method=m["Cash"] if payer is caretaker or rnd.random() < .5
                                   else m["UPI"], paid_by=payer, recorded_by=op))
        db.session.add(Expense(date=start + timedelta(days=min(4, (last_day - start).days)),
                               category=c["Accountant fee"], amount=5000, description="Monthly fee",
                               paid_to="S. Menon", method=m["Bank"], paid_by=owner, recorded_by=owner))
    db.session.commit()

    # handovers: leave each accountant holding some cash
    for op in (menon, nair):
        for i in range(11, 0, -2):
            amt = max(S.cash_in_hand(op) - rnd.randint(5000, 15000), 0) // 1000 * 1000
            if amt:
                d = S.period_start(S.add_months(p0, -i)) + timedelta(days=20)
                db.session.add(CashHandover(operator_id=op.id, date=d, amount=amt, to="Owner's HDFC account",
                                            reference=f"Slip {rnd.randint(1000, 9999)}"))
                db.session.commit()


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--owner-email")
    ap.add_argument("--owner-name", default="Owner")
    ap.add_argument("--demo", action="store_true", help="add made-up demo data")
    args = ap.parse_args()
    app = create_app()
    with app.app_context():
        db.create_all()
        seed_lists()
        if args.demo:
            if Property.query.first():
                sys.exit("The database already has properties. Demo data is only added to an empty database.")
            seed_demo(date.today())
            print("Demo data added. Sign in as owner@example.com / owner-demo-1 "
                  "or menon@example.com / accountant-demo-1")
        elif args.owner_email:
            pw = getpass.getpass("Password for the owner (8+ characters): ")
            if len(pw) < 8 or pw != getpass.getpass("Again: "):
                sys.exit("Passwords must match and have at least 8 characters.")
            make_user(args.owner_name, args.owner_email.strip().lower(), pw, "owner")
            print(f"Owner login ready: {args.owner_email}")
        else:
            ap.print_help()


if __name__ == "__main__":
    main()
