"""Database tables for RentDesk (10 tables, see the plan)."""
from datetime import date, datetime, timezone

from flask_login import UserMixin
from flask_sqlalchemy import SQLAlchemy
from werkzeug.security import check_password_hash, generate_password_hash

db = SQLAlchemy()


class User(UserMixin, db.Model):
    """Owner, operator (accountant) or payer (a "Paid by" person with no login)."""
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), nullable=False)
    email = db.Column(db.String(200), unique=True)
    phone = db.Column(db.String(40))
    password_hash = db.Column(db.String(300))
    role = db.Column(db.String(20), nullable=False, default="operator")  # owner / operator / payer
    active = db.Column(db.Boolean, nullable=False, default=True)
    failed_logins = db.Column(db.Integer, nullable=False, default=0)
    locked_until = db.Column(db.DateTime)

    properties = db.relationship("Property", back_populates="operator")

    @property
    def is_active(self):  # used by Flask-Login
        return self.active and self.can_log_in

    @property
    def can_log_in(self):
        return self.role in ("owner", "operator") and bool(self.password_hash) and bool(self.email)

    @property
    def is_owner(self):
        return self.role == "owner"

    def set_password(self, password):
        self.password_hash = generate_password_hash(password)

    def check_password(self, password):
        return bool(self.password_hash) and check_password_hash(self.password_hash, password)


class Category(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(80), nullable=False, unique=True)
    active = db.Column(db.Boolean, nullable=False, default=True)


class PaymentMethod(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(80), nullable=False, unique=True)
    counts_as_cash = db.Column(db.Boolean, nullable=False, default=False)
    active = db.Column(db.Boolean, nullable=False, default=True)


class Property(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), nullable=False)
    address = db.Column(db.String(300))
    city = db.Column(db.String(80))
    country = db.Column(db.String(80), nullable=False, default="India")
    currency = db.Column(db.String(3), nullable=False, default="INR")
    operator_id = db.Column(db.Integer, db.ForeignKey("user.id"))
    notes = db.Column(db.Text)
    archived = db.Column(db.Boolean, nullable=False, default=False)

    operator = db.relationship("User", back_populates="properties")
    tenancies = db.relationship("Tenancy", back_populates="property", order_by="Tenancy.start_date")

    def active_tenancy(self, today=None):
        """The tenancy that is not over yet (current or starting soon), or None if vacant."""
        today = today or date.today()
        for t in reversed(self.tenancies):
            if t.end_date is None or t.end_date >= today:
                return t
        return None

    def is_vacant(self, today=None):
        return self.active_tenancy(today) is None


class Tenant(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), nullable=False)
    phone = db.Column(db.String(40))
    email = db.Column(db.String(200))
    id_note = db.Column(db.String(200))

    tenancies = db.relationship("Tenancy", back_populates="tenant")


class Tenancy(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    property_id = db.Column(db.Integer, db.ForeignKey("property.id"), nullable=False)
    tenant_id = db.Column(db.Integer, db.ForeignKey("tenant.id"), nullable=False)
    monthly_rent = db.Column(db.Integer, nullable=False)
    due_day = db.Column(db.Integer, nullable=False, default=1)
    start_date = db.Column(db.Date, nullable=False)
    end_date = db.Column(db.Date)  # optional; blank = open-ended

    property = db.relationship("Property", back_populates="tenancies")
    tenant = db.relationship("Tenant", back_populates="tenancies")
    charges = db.relationship("RentCharge", back_populates="tenancy", order_by="RentCharge.period",
                              cascade="all, delete-orphan")
    deposit = db.relationship("Deposit", back_populates="tenancy", uselist=False)

    def is_current(self, today=None):
        today = today or date.today()
        return self.end_date is None or self.end_date >= today


class RentCharge(db.Model):
    __table_args__ = (db.UniqueConstraint("tenancy_id", "period"),)
    id = db.Column(db.Integer, primary_key=True)
    tenancy_id = db.Column(db.Integer, db.ForeignKey("tenancy.id"), nullable=False)
    period = db.Column(db.String(7), nullable=False)  # YYYY-MM
    amount = db.Column(db.Integer, nullable=False)
    due_date = db.Column(db.Date, nullable=False)
    paid_on = db.Column(db.Date)
    method_id = db.Column(db.Integer, db.ForeignKey("payment_method.id"))
    recorded_by_id = db.Column(db.Integer, db.ForeignKey("user.id"))
    advance = db.Column(db.Boolean, nullable=False, default=False)  # paid ahead as part of a multi-month payment
    note = db.Column(db.String(300))

    tenancy = db.relationship("Tenancy", back_populates="charges")
    method = db.relationship("PaymentMethod")
    recorded_by = db.relationship("User")


class Expense(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    date = db.Column(db.Date, nullable=False)
    category_id = db.Column(db.Integer, db.ForeignKey("category.id"), nullable=False)
    amount = db.Column(db.Integer, nullable=False)
    description = db.Column(db.String(300))
    property_id = db.Column(db.Integer, db.ForeignKey("property.id"))  # optional; blank = General
    method_id = db.Column(db.Integer, db.ForeignKey("payment_method.id"))
    paid_by_id = db.Column(db.Integer, db.ForeignKey("user.id"))
    recorded_by_id = db.Column(db.Integer, db.ForeignKey("user.id"))

    category = db.relationship("Category")
    property = db.relationship("Property")
    method = db.relationship("PaymentMethod")
    paid_by = db.relationship("User", foreign_keys=[paid_by_id])
    recorded_by = db.relationship("User", foreign_keys=[recorded_by_id])


class Deposit(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    tenancy_id = db.Column(db.Integer, db.ForeignKey("tenancy.id"), nullable=False, unique=True)
    amount = db.Column(db.Integer, nullable=False)
    received_on = db.Column(db.Date, nullable=False)
    method_id = db.Column(db.Integer, db.ForeignKey("payment_method.id"))
    recorded_by_id = db.Column(db.Integer, db.ForeignKey("user.id"))
    note = db.Column(db.String(300))
    refunded_on = db.Column(db.Date)
    refunded_amount = db.Column(db.Integer)
    refund_method_id = db.Column(db.Integer, db.ForeignKey("payment_method.id"))
    refunded_by_id = db.Column(db.Integer, db.ForeignKey("user.id"))
    deductions = db.Column(db.Integer)
    deduction_note = db.Column(db.String(300))

    tenancy = db.relationship("Tenancy", back_populates="deposit")
    method = db.relationship("PaymentMethod", foreign_keys=[method_id])
    refund_method = db.relationship("PaymentMethod", foreign_keys=[refund_method_id])

    @property
    def held(self):
        return 0 if self.refunded_on else self.amount


class CashHandover(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    operator_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    date = db.Column(db.Date, nullable=False)
    amount = db.Column(db.Integer, nullable=False)
    to = db.Column(db.String(200))
    note = db.Column(db.String(300))
    recorded_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc).replace(tzinfo=None))

    operator = db.relationship("User")
