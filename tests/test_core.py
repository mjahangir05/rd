from datetime import date, timedelta

import pytest
from flask import g

import services as S
from app import create_app, fmt_date, indian_number
from models import (CashHandover, Category, Deposit, Expense, Payment, PaymentMethod, Property, PropertyGroup,
                    RentCharge, Tenancy, Tenant, User, db)
from seed import seed_lists

TODAY = date(2026, 12, 9)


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
        pune, kochi = PropertyGroup(name="Pune"), PropertyGroup(name="Kochi")
        db.session.add_all([owner, a, b, pune, kochi])
        db.session.add_all([Property(name="Flat A", operator=a, group=pune),
                            Property(name="Flat B", operator=b, group=kochi)])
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


def method(name):
    return PaymentMethod.query.filter_by(name=name).one()


def user(email):
    return User.query.filter_by(email=email).one()


def tenancy_of(name):
    return Tenancy.query.join(Property).filter(Property.name == name).one()


def add_tenant(client, prop_name, start="2026-10-01", rent="20,000", **extra):
    data = {"tenant_name": "T " + prop_name, "monthly_rent": rent, "start_date": start, "due_day": "1"}
    data.update(extra)
    return client.post(f"/admin/properties/{prop(prop_name).id}/tenant", data=data, follow_redirects=True)


def pay(client, prop_name, amount, **extra):
    data = {"amount": str(amount), "method_id": method(extra.pop("via", "Cash")).id, "paid_on": "2026-12-05"}
    data.update(extra)
    return client.post(f"/tenancy/{tenancy_of(prop_name).id}/pay", data=data, follow_redirects=True)


# ------------------------------------------------------------------ status bands

@pytest.mark.parametrize("days,key", [(0, "due"), (14, "due"), (15, "outstanding"), (29, "outstanding"),
                                      (30, "overdue"), (89, "overdue"), (90, "laggard"), (400, "laggard")])
def test_status_bands(app, days, key):
    t = Tenancy(property=prop("Flat A"), tenant=Tenant(name="X"), monthly_rent=10000, start_date=date(2026, 1, 1))
    db.session.add(t); db.session.commit()
    S.ensure_charges(TODAY)
    c = t.charges[0]
    assert S.charge_status(c, c.due_date + timedelta(days=days))[0] == key


def test_due_day_other_than_first(app):
    t = Tenancy(property=prop("Flat A"), tenant=Tenant(name="X"), monthly_rent=10000, due_day=10,
                start_date=date(2026, 12, 1))
    db.session.add(t); db.session.commit()
    S.ensure_charges(TODAY)
    assert t.charges[0].due_date == date(2026, 12, 10)
    assert S.charge_status(t.charges[0], date(2026, 12, 26))[0] == "outstanding"


# ------------------------------------------------------------------ payments

def test_part_payment_oldest_first(app, owner):
    add_tenant(owner, "Flat A", start="2026-10-01", rent="22000")
    r = pay(owner, "Flat A", 30000)
    assert "part paid" in r.text
    oct_, nov, dec = tenancy_of("Flat A").charges
    assert oct_.is_paid and oct_.paid == 22000
    assert nov.paid == 8000 and nov.balance == 14000
    assert dec.paid == 0
    assert "part paid" in S.charge_status(nov, TODAY)[1]


def test_extra_money_pays_future_months(app, owner):
    add_tenant(owner, "Flat A", start="2026-12-01")
    pay(owner, "Flat A", 70000, paid_on="2026-12-02")
    charges = tenancy_of("Flat A").charges
    assert [(c.period, c.paid) for c in charges] == [("2026-12", 20000), ("2027-01", 20000), ("2027-02", 20000),
                                                     ("2027-03", 10000)]
    assert S.charge_status(charges[1], TODAY)[0] == "advance"
    m = S.dashboard(user("owner@x.com"), "2026-12", TODAY)
    assert m["collected"] == 20000 and m["advance"] == 50000
    S.ensure_charges(date(2027, 4, 5))  # no duplicate months when they arrive
    assert RentCharge.query.count() == 5


def test_advance_stops_at_end_date_and_keeps_credit(app, owner):
    add_tenant(owner, "Flat A", start="2026-12-01", end_date="2027-01-15")
    pay(owner, "Flat A", 50000)
    t = tenancy_of("Flat A")
    assert [c.period for c in t.charges] == ["2026-12", "2027-01"]
    assert t.payments[0].unallocated == 10000


def test_undo_payment(app, owner):
    add_tenant(owner, "Flat A", start="2026-12-01")
    pay(owner, "Flat A", 60000)
    pid = Payment.query.one().id
    owner.post(f"/payment/{pid}/undo")
    t = tenancy_of("Flat A")
    assert Payment.query.count() == 0
    assert [c.period for c in t.charges] == ["2026-12"]  # created future months removed
    assert t.charges[0].balance == 20000


def test_payment_requires_amount(app, owner):
    add_tenant(owner, "Flat A", start="2026-12-01")
    r = pay(owner, "Flat A", "")
    assert "Enter the amount" in r.text and Payment.query.count() == 0


# ------------------------------------------------------------------ properties and tenants

def test_add_property_with_tenant_and_deposit_in_one_form(app, owner):
    owner.post("/admin/properties/add", data={
        "name": "Villa C", "group_id": PropertyGroup.query.filter_by(name="Pune").one().id,
        "tenant_name": "New T", "monthly_rent": "30000", "start_date": "2026-11-01", "due_day": "1",
        "dep_amount": "60000", "dep_method_id": method("Bank").id})
    p = prop("Villa C")
    t = p.active_tenancy(TODAY)
    assert p.group.name == "Pune" and t.tenant.name == "New T" and t.deposit.amount == 60000
    assert [c.period for c in t.charges] == ["2026-11", "2026-12"]


def test_add_property_without_tenant_is_vacant(app, owner):
    owner.post("/admin/properties/add", data={"name": "Empty"})
    assert prop("Empty").is_vacant(TODAY)


def test_cannot_add_second_tenant(app, owner):
    add_tenant(owner, "Flat A")
    r = add_tenant(owner, "Flat A", tenant_name="Second")
    assert "already has a tenant" in r.text and Tenancy.query.count() == 1


def test_end_tenancy_and_preset_end(app, owner):
    add_tenant(owner, "Flat A", start="2026-09-01")
    t = tenancy_of("Flat A")
    owner.post(f"/tenancy/{t.id}/end", data={"end_date": "2026-11-20"})
    assert [c.period for c in t.charges] == ["2026-09", "2026-10", "2026-11"]
    assert prop("Flat A").is_vacant(TODAY)
    add_tenant(owner, "Flat B", start="2026-11-01", end_date="2027-01-31")
    S.ensure_charges(date(2027, 6, 1))
    assert [c.period for c in tenancy_of("Flat B").charges] == ["2026-11", "2026-12", "2027-01"]


def test_delete_property_removes_everything(app, owner):
    add_tenant(owner, "Flat A", dep_amount="5000", dep_method_id=method("Cash").id)
    pay(owner, "Flat A", 20000)
    owner.post(f"/admin/properties/{prop('Flat A').id}/delete")
    assert Property.query.filter_by(name="Flat A").count() == 0
    assert (Tenancy.query.count(), RentCharge.query.count(), Payment.query.count(), Deposit.query.count(),
            Tenant.query.count()) == (0, 0, 0, 0, 0)


def test_delete_tenancy(app, owner):
    add_tenant(owner, "Flat A")
    owner.post(f"/admin/tenancies/{tenancy_of('Flat A').id}/delete")
    assert Tenancy.query.count() == 0 and prop("Flat A").is_vacant(TODAY)


def test_operator_cannot_delete_or_add_property(app, acc_a):
    assert acc_a.post(f"/admin/properties/{prop('Flat A').id}/delete").status_code == 403
    assert acc_a.post("/admin/properties/add", data={"name": "Sneaky"}).status_code == 403


# ------------------------------------------------------------------ groups, expenses

def test_group_filters(app, owner):
    add_tenant(owner, "Flat A"); add_tenant(owner, "Flat B")
    pune = PropertyGroup.query.filter_by(name="Pune").one()
    r = owner.get(f"/rent?month=2026-12&group={pune.id}")
    assert "T Flat A" in r.text and "T Flat B" not in r.text
    m = S.dashboard(user("owner@x.com"), "2026-12", TODAY, str(pune.id))
    assert m["expected"] == 20000 and m["property_count"] == 1


def test_expense_with_group_and_paid_to(app, owner):
    pune = PropertyGroup.query.filter_by(name="Pune").one()
    owner.post("/expenses/add", data={"date": "2026-12-03", "category_id": Category.query.first().id,
                                      "amount": "1500", "group_id": pune.id, "paid_to": "Kumar Repairs",
                                      "method_id": method("Cash").id})
    e = Expense.query.one()
    assert e.group.name == "Pune" and e.paid_to == "Kumar Repairs"
    assert "Kumar Repairs" in owner.get(f"/expenses?month=2026-12&group={pune.id}").text
    assert "Kumar Repairs" not in owner.get("/expenses?month=2026-12&group=none").text


def test_delete_group_keeps_properties(app, owner):
    pune = PropertyGroup.query.filter_by(name="Pune").one()
    owner.post(f"/admin/groups/{pune.id}/delete")
    assert prop("Flat A").group_id is None and PropertyGroup.query.count() == 1


def test_category_in_use_cannot_be_deleted(app, owner):
    cat = Category.query.first()
    db.session.add(Expense(date=TODAY, category=cat, amount=100)); db.session.commit()
    r = owner.post(f"/admin/categories/{cat.id}/delete", follow_redirects=True)
    assert "can&#39;t be deleted" in r.text and db.session.get(Category, cat.id)
    unused = Category.query.filter(Category.id != cat.id).first()
    owner.post(f"/admin/categories/{unused.id}/delete")
    assert db.session.get(Category, unused.id) is None


def test_edit_payment_method(app, owner):
    upi = method("UPI")
    owner.post(f"/admin/methods/{upi.id}/rename", data={"name": "UPI / GPay", "counts_as_cash": ""})
    assert upi.name == "UPI / GPay" and not upi.counts_as_cash


# ------------------------------------------------------------------ cash, handover, dashboard money

def test_cash_in_hand_and_handover_fields(app, acc_a):
    add_tenant(acc_a, "Flat A", start="2026-11-01", dep_amount="10000", dep_method_id=str(method("Cash").id))
    a = user("a@x.com")
    pay(acc_a, "Flat A", 20000, via="Cash")
    pay(acc_a, "Flat A", 20000, via="Bank")  # bank goes straight to the owner
    acc_a.post("/expenses/add", data={"date": "2026-12-03", "category_id": Category.query.first().id,
                                      "amount": "1500", "method_id": method("Cash").id, "paid_by_id": a.id})
    acc_a.post("/handover", data={"amount": "5000", "date": "2026-12-05", "to": "Owner HDFC",
                                  "reference": "Slip 42"})
    h = CashHandover.query.one()
    assert (h.to, h.reference, h.operator_id) == ("Owner HDFC", "Slip 42", a.id)
    assert S.cash_in_hand(a) == 20000 + 10000 - 1500 - 5000


def test_net_income_and_received_by_you(app, owner):
    add_tenant(owner, "Flat A", start="2026-12-01")
    add_tenant(owner, "Flat B", start="2026-12-01")
    pay(owner, "Flat A", 20000, via="Cash")
    pay(owner, "Flat B", 20000, via="UPI")
    db.session.add(Expense(date=date(2026, 12, 2), category=Category.query.first(), amount=3000))
    db.session.add(CashHandover(operator_id=user("a@x.com").id, date=date(2026, 12, 6), amount=15000))
    db.session.commit()
    m = S.dashboard(user("owner@x.com"), "2026-12", TODAY)
    assert m["collected"] == 40000 and m["expenses"] == 3000 and m["net"] == 37000
    assert m["direct"] == 20000 and m["handovers"] == 15000 and m["received"] == 35000


def test_dashboard_bands_and_bar(app, owner):
    add_tenant(owner, "Flat A", start="2026-08-01")  # Aug-Dec unpaid
    m = S.dashboard(user("owner@x.com"), "2026-12", TODAY)
    b = m["bands"]
    assert b["due"]["count"] == 1          # Dec, 8 days
    assert b["overdue"]["count"] == 2      # Nov (38d), Oct (68d)
    assert b["laggard"]["count"] == 2      # Sep (99d), Aug (130d)
    assert b["laggard"]["amount"] == 40000
    assert m["laggards"][0]["months"] == 2
    assert round(sum(x["pct"] for x in m["bar"])) == 100
    r = owner.get("/")
    assert 'class="sbar"' in r.text and "Laggards" in r.text


# ------------------------------------------------------------------ people and sign in

def test_staff_cannot_sign_in_and_owner_sets_password(app, owner):
    owner.post("/admin/people/add", data={"name": "Ravi", "role": "staff"})
    ravi = User.query.filter_by(name="Ravi").one()
    assert ravi.role == "staff" and not ravi.can_log_in
    owner.post(f"/admin/people/{ravi.id}/edit", data={"name": "Ravi", "role": "operator", "email": "ravi@x.com",
                                                       "password": "ravi-pass-1"})
    assert ravi.role == "operator" and ravi.can_log_in
    c = app.test_client()
    assert "Sign out" in login(c, "ravi@x.com", "ravi-pass-1").text


def test_add_owner_account(app, owner):
    owner.post("/admin/people/add", data={"name": "Co-owner", "role": "owner", "email": "co@x.com",
                                          "password": "co-owner-1"})
    assert user("co@x.com").is_owner


def test_person_in_use_cannot_be_deleted(app, owner):
    a = user("a@x.com")
    db.session.add(CashHandover(operator_id=a.id, date=TODAY, amount=100)); db.session.commit()
    r = owner.post(f"/admin/people/{a.id}/delete", follow_redirects=True)
    assert "Deactivate them instead" in r.text
    b = user("b@x.com")
    owner.post(f"/admin/people/{b.id}/delete")
    assert User.query.filter_by(email="b@x.com").count() == 0 and prop("Flat B").operator_id is None


def test_cannot_delete_or_demote_self(app, owner):
    me = user("owner@x.com")
    owner.post(f"/admin/people/{me.id}/delete")
    owner.post(f"/admin/people/{me.id}/edit", data={"name": "Owner", "role": "staff", "email": "owner@x.com"})
    assert me.role == "owner"


def test_operator_sees_only_own_properties(app, owner, acc_a):
    add_tenant(owner, "Flat A"); add_tenant(owner, "Flat B")
    r = acc_a.get("/rent?month=2026-12")
    assert "T Flat A" in r.text and "T Flat B" not in r.text
    assert acc_a.get(f"/property/{prop('Flat B').id}").status_code == 403
    assert acc_a.post(f"/tenancy/{tenancy_of('Flat B').id}/pay",
                      data={"amount": "1", "method_id": method("Cash").id}).status_code == 403
    assert acc_a.get("/admin/people").status_code == 403
    assert acc_a.get("/admin/properties").status_code == 200


def test_login_required_and_lockout(app):
    c = app.test_client()
    assert c.get("/").status_code == 302
    for _ in range(5):
        login(c, "a@x.com", "wrong")
    assert "Too many attempts" in login(c, "a@x.com", "acc-pass-1").text


def test_csrf_required(tmp_path):
    app = create_app({"SQLALCHEMY_DATABASE_URI": f"sqlite:///{tmp_path}/c.db", "SECRET_KEY": "x"})
    assert app.test_client().post("/login", data={"email": "a", "password": "b"}).status_code == 400


# ------------------------------------------------------------------ page furniture

def test_favicon_footer_and_icon_button(app, owner):
    assert app.test_client().get("/favicon.ico").status_code == 200
    r = owner.get("/")
    assert 'id="eye"' in r.text and 'aria-label="Hide amounts"' in r.text
    assert "© 2026 mj" in r.text


def test_money_format_and_hide_wrapper(app, owner):
    assert indian_number(1234567) == "12,34,567" and indian_number(999) == "999"
    add_tenant(owner, "Flat A")
    assert '<span class="amt"><span class="amt-v">₹20,000</span>' in owner.get("/").text


def test_date_format_works_on_windows():
    # Windows strftime rejects "%-d", so fmt_date must never pass it through.
    assert fmt_date(date(2026, 12, 9)) == "9 Dec 2026"
    assert fmt_date(date(2026, 12, 9), "%-d %b") == "9 Dec"
    assert fmt_date(None) == ""


def test_rent_filter_includes_earlier_late_months(app, owner):
    add_tenant(owner, "Flat A", start="2026-08-01")
    r = owner.get("/rent?month=2026-12&status=laggard")
    assert r.text.count("T Flat A") >= 2  # Aug and Sep rows
    assert "1 Aug" in r.text and "1 Sep" in r.text
