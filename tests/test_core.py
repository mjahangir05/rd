from datetime import date

import pytest
from flask import g

import services as S
from app import create_app, fmt_date, indian_number
from models import (CashHandover, Category, Deposit, Expense, PaymentMethod, Property, RentCharge, Tenancy,
                    Tenant, User, db)
from seed import seed_lists

TODAY = date(2026, 12, 8)


@pytest.fixture
def app(tmp_path):
    app = create_app({"SQLALCHEMY_DATABASE_URI": f"sqlite:///{tmp_path}/t.db", "TODAY": TODAY,
                      "TESTING_NO_CSRF": True, "SECRET_KEY": "test"})
    # The tests keep one app context open, so clear Flask-Login's per-context user before each request.
    app.before_request_funcs.setdefault(None, []).insert(0, lambda: g.pop("_login_user", None) and None)
    with app.app_context():
        seed_lists()
        owner = User(name="Owner", email="owner@x.com", role="owner"); owner.set_password("owner-pass-1")
        a = User(name="Acc A", email="a@x.com", role="operator"); a.set_password("acc-pass-1")
        b = User(name="Acc B", email="b@x.com", role="operator"); b.set_password("acc-pass-2")
        db.session.add_all([owner, a, b])
        db.session.add_all([Property(name="Flat A", operator=a), Property(name="Flat B", operator=b)])
        db.session.commit()
        yield app


def login(client, email, pw):
    return client.post("/login", data={"email": email, "password": pw}, follow_redirects=True)


@pytest.fixture
def owner(app):
    c = app.test_client(); login(c, "owner@x.com", "owner-pass-1"); return c


@pytest.fixture
def acc_a(app):
    c = app.test_client(); login(c, "a@x.com", "acc-pass-1"); return c


def prop(name):
    return Property.query.filter_by(name=name).one()


def cash():
    return PaymentMethod.query.filter_by(name="Cash").one()


def add_tenant(client, prop_name, start="2026-10-01", **extra):
    data = {"property_id": prop(prop_name).id, "name": "T " + prop_name, "monthly_rent": "20,000",
            "start_date": start, "due_day": "1"}
    data.update(extra)
    return client.post("/admin/tenants/add", data=data, follow_redirects=True)


# ------------------------------------------------------------------ properties and tenants

def test_new_property_starts_vacant(owner):
    owner.post("/admin/properties/add", data={"name": "Villa C", "city": "Goa"})
    p = prop("Villa C")
    assert p.is_vacant(TODAY) and p.country == "India" and p.currency == "INR"


def test_add_tenant_charges_from_start_month(owner):
    add_tenant(owner, "Flat A", start="2026-10-15")
    t = Tenancy.query.one()
    assert t.due_day == 1
    assert [c.period for c in t.charges] == ["2026-10", "2026-11", "2026-12"]
    assert all(c.amount == 20000 for c in t.charges)
    assert t.charges[0].due_date == date(2026, 10, 1)


def test_only_vacant_properties_offered(owner):
    add_tenant(owner, "Flat A")
    r = owner.get("/admin/tenants")
    form = r.text.split('action="/admin/tenants/add"')[1].split("</form>")[0]
    assert "Flat B" in form and "Flat A</option>" not in form
    r = add_tenant(owner, "Flat A", name="Second")  # refused: already let
    assert "already has a tenant" in r.text
    assert Tenancy.query.count() == 1


def test_end_tenancy_stops_charges_keeps_arrears(app, owner):
    add_tenant(owner, "Flat A", start="2026-09-01")
    t = Tenancy.query.one()
    owner.post(f"/tenancy/{t.id}/end", data={"end_date": "2026-11-20"})
    assert [c.period for c in t.charges] == ["2026-09", "2026-10", "2026-11"]  # Dec removed
    assert all(c.paid_on is None for c in t.charges)  # arrears kept
    S.ensure_charges(date(2027, 3, 1))
    assert RentCharge.query.count() == 3
    assert prop("Flat A").is_vacant(TODAY)


def test_preset_end_date(app, owner):
    add_tenant(owner, "Flat A", start="2026-11-01", end_date="2027-01-31")
    S.ensure_charges(date(2027, 6, 1))
    t = Tenancy.query.one()
    assert [c.period for c in t.charges] == ["2026-11", "2026-12", "2027-01"]
    assert not prop("Flat A").is_vacant(date(2027, 1, 31))
    assert prop("Flat A").is_vacant(date(2027, 2, 1))


def test_deposit_is_not_rent(app, owner):
    add_tenant(owner, "Flat A", dep_amount="40000", dep_method_id=str(cash().id))
    d = Deposit.query.one()
    assert d.amount == 40000
    m = S.dashboard(User.query.filter_by(role="owner").one(), "2026-12", TODAY)
    assert m["collected"] == 0 and m["deposits_held"] == 40000


# ------------------------------------------------------------------ status, payments

def test_status_rules(app):
    t = Tenancy(property=prop("Flat A"), tenant=Tenant(name="X"), monthly_rent=10000, due_day=10,
                start_date=date(2026, 11, 1))
    db.session.add(t); db.session.commit()
    S.ensure_charges(TODAY)
    nov, dec = t.charges
    assert S.charge_status(nov, TODAY)[:2] == ("overdue", "Overdue")
    assert S.charge_status(nov, TODAY)[2] == 28
    assert S.charge_status(dec, TODAY)[0] == "due"
    assert S.charge_status(dec, date(2026, 12, 10))[0] == "due"  # due on the day itself
    assert S.charge_status(dec, date(2026, 12, 11))[0] == "overdue"
    S.mark_paid(dec, TODAY, cash(), 1, None)
    assert S.charge_status(dec, TODAY)[0] == "paid"


def test_advance_payment_counts_in_own_month(app, owner):
    add_tenant(owner, "Flat A", start="2026-12-01")
    dec = RentCharge.query.one()
    owner.post(f"/rent/{dec.id}/pay", data={"method_id": cash().id, "paid_on": "2026-12-02", "months": "3"})
    charges = Tenancy.query.one().charges
    assert [(c.period, bool(c.paid_on), c.advance) for c in charges] == [
        ("2026-12", True, False), ("2027-01", True, True), ("2027-02", True, True)]
    u = User.query.filter_by(role="owner").one()
    m = S.dashboard(u, "2026-12", TODAY)
    assert m["collected"] == 20000 and m["advance"] == 40000
    S.ensure_charges(date(2027, 3, 5))  # no duplicates when those months arrive
    assert RentCharge.query.count() == 4
    assert S.charge_status(charges[1], date(2027, 1, 20))[0] == "advance"


def test_advance_stops_at_end_date(app, owner):
    add_tenant(owner, "Flat A", start="2026-12-01", end_date="2027-01-15")
    dec = RentCharge.query.one()
    owner.post(f"/rent/{dec.id}/pay", data={"method_id": cash().id, "months": "6"})
    assert [c.period for c in Tenancy.query.one().charges] == ["2026-12", "2027-01"]


def test_undo_payment(app, owner):
    add_tenant(owner, "Flat A", start="2026-12-01")
    c = RentCharge.query.one()
    owner.post(f"/rent/{c.id}/pay", data={"method_id": cash().id})
    owner.post(f"/rent/{c.id}/undo")
    assert c.paid_on is None and c.method_id is None


# ------------------------------------------------------------------ cash in hand, dashboard

def test_cash_in_hand(app, acc_a):
    add_tenant(acc_a, "Flat A", start="2026-11-01", dep_amount="10000", dep_method_id=str(cash().id))
    a = User.query.filter_by(email="a@x.com").one()
    bank = PaymentMethod.query.filter_by(name="Bank").one()
    nov, dec = Tenancy.query.one().charges
    acc_a.post(f"/rent/{nov.id}/pay", data={"method_id": cash().id})
    acc_a.post(f"/rent/{dec.id}/pay", data={"method_id": bank.id})  # bank goes straight to owner
    cat = Category.query.first()
    acc_a.post("/expenses/add", data={"date": "2026-12-03", "category_id": cat.id, "amount": "1500",
                                      "method_id": cash().id, "paid_by_id": a.id})
    acc_a.post("/handover", data={"amount": "5000", "date": "2026-12-05"})
    assert S.cash_in_hand(a) == 20000 + 10000 - 1500 - 5000


def test_dashboard_totals(app, owner):
    add_tenant(owner, "Flat A", start="2026-11-01")
    add_tenant(owner, "Flat B", start="2026-12-01")
    a_nov = Tenancy.query.join(Property).filter(Property.name == "Flat A").one().charges[0]
    b_dec = Tenancy.query.join(Property).filter(Property.name == "Flat B").one().charges[0]
    S.mark_paid(b_dec, TODAY, cash(), 1, None)
    db.session.add(Expense(date=date(2026, 12, 2), category=Category.query.first(), amount=3000))
    db.session.commit()
    u = User.query.filter_by(role="owner").one()
    m = S.dashboard(u, "2026-12", TODAY)
    assert m["expected"] == 40000 and m["collected"] == 20000 and m["outstanding"] == 20000
    assert m["rate"] == 50 and m["paid_count"] == 1 and m["charge_count"] == 2
    assert m["overdue_count"] == 1  # Flat A Dec, due on the 1st
    assert m["arrears"] == 40000  # Flat A Nov + Dec
    assert m["expenses"] == 3000 and m["net"] == 17000
    assert m["occupied"] == 2 and m["property_count"] == 2
    assert len(m["chart"]["labels"]) == 12 and m["chart"]["collected"][-1] == 20000
    assert a_nov in [r["charge"] for r in m["overdue_list"]]


# ------------------------------------------------------------------ access and sign in

def test_operator_sees_only_own_properties(app, owner, acc_a):
    add_tenant(owner, "Flat A"); add_tenant(owner, "Flat B")
    r = acc_a.get("/rent?month=2026-12")
    assert "T Flat A" in r.text and "T Flat B" not in r.text
    assert acc_a.get(f"/property/{prop('Flat B').id}").status_code == 403
    b_charge = Tenancy.query.join(Property).filter(Property.name == "Flat B").one().charges[0]
    assert acc_a.post(f"/rent/{b_charge.id}/pay", data={"method_id": cash().id}).status_code == 403
    assert acc_a.get("/admin/properties").status_code == 403
    assert acc_a.get("/admin/tenants").status_code == 200
    assert acc_a.post("/admin/properties/add", data={"name": "Sneaky"}).status_code == 403
    a = User.query.filter_by(email="a@x.com").one()
    assert [p.name for p in S.visible_properties(a)] == ["Flat A"]


def test_login_required_and_lockout(app):
    c = app.test_client()
    assert c.get("/").status_code == 302
    for _ in range(5):
        r = login(c, "a@x.com", "wrong")
    r = login(c, "a@x.com", "acc-pass-1")
    assert "Too many attempts" in r.text
    assert c.get("/").status_code == 302


def test_payer_and_deactivated_cannot_log_in(app, owner):
    owner.post("/admin/people/add", data={"name": "Plumber", "role": "payer"})
    assert User.query.filter_by(name="Plumber").one().can_log_in is False
    a = User.query.filter_by(email="a@x.com").one()
    owner.post(f"/admin/people/{a.id}/toggle")
    c = app.test_client()
    assert "don&#39;t match" in login(c, "a@x.com", "acc-pass-1").text


def test_csrf_required(tmp_path):
    app = create_app({"SQLALCHEMY_DATABASE_URI": f"sqlite:///{tmp_path}/c.db", "SECRET_KEY": "x"})
    assert app.test_client().post("/login", data={"email": "a", "password": "b"}).status_code == 400


def test_money_format_and_hide_wrapper(app, owner):
    assert indian_number(1234567) == "12,34,567" and indian_number(999) == "999"
    add_tenant(owner, "Flat A")
    r = owner.get("/")
    assert '<span class="amt"><span class="amt-v">₹20,000</span>' in r.text


def test_date_format_works_on_windows():
    # Windows strftime rejects "%-d", so fmt_date must never pass it through.
    assert fmt_date(date(2026, 12, 9)) == "9 Dec 2026"
    assert fmt_date(date(2026, 12, 9), "%-d %b") == "9 Dec"
    assert fmt_date(date(2026, 12, 19), "%b %Y") == "Dec 2026"
    assert fmt_date(None) == ""
