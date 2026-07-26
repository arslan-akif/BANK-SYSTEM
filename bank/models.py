"""Data models for the Zaiham Bank Management System.

Three tables back the whole system, mirroring the PRD:

* ``User``        — authentication + a Customer/Admin role.
* ``Account``     — a bank account owned by a user (number, balance, status).
* ``Transaction`` — an immutable record of a deposit, withdrawal or transfer.
"""

import calendar
import secrets
from datetime import date, timedelta
from decimal import Decimal

import pyotp
from django.conf import settings
from django.contrib.auth.hashers import check_password, make_password
from django.contrib.auth.models import AbstractUser, UserManager as BaseUserManager
from django.db import models
from django.utils import timezone


def normalize_recovery_code(code: str) -> str:
    """Strip formatting so 'ab12c-de34f', 'AB12C DE34F' etc. all compare equal."""
    return "".join(ch for ch in (code or "").lower() if ch.isalnum())


class UserManager(BaseUserManager):
    """User manager that stores blank emails as NULL.

    ``email`` is unique, but users can be created without one (e.g. via
    ``createsuperuser`` shortcuts or tests). SQLite/Postgres allow many NULLs
    but only one ``''`` — so we normalise empty strings to NULL to keep the
    unique constraint from tripping on accounts that simply have no email.
    """

    def _create_user(self, username, email, password, **extra_fields):
        if not username:
            raise ValueError("The given username must be set")
        # Blank email -> NULL, so multiple email-less users don't collide.
        email = self.normalize_email(email) or None
        username = self.model.normalize_username(username)
        user = self.model(username=username, email=email, **extra_fields)
        user.password = make_password(password)
        user.save(using=self._db)
        return user


class User(AbstractUser):
    """Custom user with a role so we can tell customers and admins apart.

    We extend Django's ``AbstractUser`` (which already gives us secure,
    hashed passwords, ``email``, ``first_name``/``last_name`` and the full
    auth machinery) and add a single ``role`` field from the PRD.
    """

    class Role(models.TextChoices):
        CUSTOMER = "customer", "Customer"
        ADMIN = "admin", "Admin"

    email = models.EmailField("email address", unique=True, null=True, blank=True)
    role = models.CharField(
        max_length=10,
        choices=Role.choices,
        default=Role.CUSTOMER,
    )

    # Two-factor authentication (TOTP / authenticator app).
    two_factor_enabled = models.BooleanField(default=False)
    totp_secret = models.CharField(max_length=32, blank=True)

    objects = UserManager()

    @property
    def is_bank_admin(self) -> bool:
        """True for staff/superusers or anyone flagged with the admin role."""
        return self.role == self.Role.ADMIN or self.is_staff

    # ---- 2FA helpers -----------------------------------------------------
    def ensure_totp_secret(self) -> str:
        """Return this user's TOTP secret, generating one if needed.

        The secret is only committed to the database when the user finishes
        enabling 2FA, so a half-finished setup leaves no trace.
        """
        if not self.totp_secret:
            self.totp_secret = pyotp.random_base32()
        return self.totp_secret

    def get_totp_uri(self) -> str:
        """Build the otpauth:// URI an authenticator app scans as a QR code."""
        secret = self.ensure_totp_secret()
        label = self.email or self.username
        return pyotp.TOTP(secret).provisioning_uri(
            name=label, issuer_name=settings.OTP_ISSUER_NAME
        )

    def verify_totp(self, code: str) -> bool:
        """Check a 6-digit code against the user's secret (±1 time step)."""
        if not self.totp_secret or not code:
            return False
        return pyotp.TOTP(self.totp_secret).verify(code.strip(), valid_window=1)

    # ---- Backup recovery codes ------------------------------------------
    def generate_recovery_codes(self, count: int = 10) -> list[str]:
        """Replace any existing codes with a fresh batch.

        Returns the plaintext codes so they can be shown to the user *once*.
        Only salted hashes are stored, so we can never display them again.
        """
        self.recovery_codes.all().delete()
        plaintext, rows = [], []
        for _ in range(count):
            raw = secrets.token_hex(5)  # 10 hex chars
            formatted = f"{raw[:5]}-{raw[5:]}"
            plaintext.append(formatted)
            rows.append(
                RecoveryCode(
                    user=self,
                    code_hash=make_password(normalize_recovery_code(formatted)),
                )
            )
        RecoveryCode.objects.bulk_create(rows)
        return plaintext

    def verify_recovery_code(self, code: str) -> bool:
        """Consume a single unused recovery code. Each code works only once."""
        normalized = normalize_recovery_code(code)
        if not normalized:
            return False
        for rc in self.recovery_codes.filter(used_at__isnull=True):
            if check_password(normalized, rc.code_hash):
                rc.used_at = timezone.now()
                rc.save(update_fields=["used_at"])
                return True
        return False

    @property
    def unused_recovery_code_count(self) -> int:
        return self.recovery_codes.filter(used_at__isnull=True).count()

    def __str__(self) -> str:
        return f"{self.get_full_name() or self.username} ({self.get_role_display()})"


class Account(models.Model):
    """A single bank account belonging to a user."""

    class Status(models.TextChoices):
        ACTIVE = "active", "Active"
        FROZEN = "frozen", "Frozen"
        CLOSED = "closed", "Closed"

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="accounts",
    )
    account_number = models.CharField(max_length=12, unique=True, editable=False)
    balance = models.DecimalField(
        max_digits=14,
        decimal_places=2,
        default=Decimal("0.00"),
    )
    status = models.CharField(
        max_length=10,
        choices=Status.choices,
        default=Status.ACTIVE,
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def save(self, *args, **kwargs):
        if not self.account_number:
            self.account_number = self._generate_account_number()
        super().save(*args, **kwargs)

    @staticmethod
    def _generate_account_number() -> str:
        """Return a unique 12-digit account number."""
        while True:
            number = "".join(str(secrets.randbelow(10)) for _ in range(12))
            if not Account.objects.filter(account_number=number).exists():
                return number

    @property
    def is_active(self) -> bool:
        return self.status == self.Status.ACTIVE

    def __str__(self) -> str:
        return f"{self.account_number} — {self.user.username}"


class Transaction(models.Model):
    """An immutable ledger entry for money moving in, out or across accounts.

    * Deposit  → ``receiver`` is set, ``sender`` is null.
    * Withdraw → ``sender`` is set, ``receiver`` is null.
    * Transfer → both ``sender`` and ``receiver`` are set.
    """

    class Type(models.TextChoices):
        DEPOSIT = "deposit", "Deposit"
        WITHDRAW = "withdraw", "Withdraw"
        TRANSFER = "transfer", "Transfer"
        LOAN = "loan", "Loan disbursement"
        REPAYMENT = "repayment", "Loan repayment"
        BILL = "bill", "Bill payment"

    class Status(models.TextChoices):
        COMPLETED = "completed", "Completed"
        FAILED = "failed", "Failed"
        PENDING = "pending", "Pending"

    sender = models.ForeignKey(
        Account,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="sent_transactions",
    )
    receiver = models.ForeignKey(
        Account,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="received_transactions",
    )
    amount = models.DecimalField(max_digits=14, decimal_places=2)
    transaction_type = models.CharField(max_length=10, choices=Type.choices)
    status = models.CharField(
        max_length=10,
        choices=Status.choices,
        default=Status.COMPLETED,
    )
    description = models.CharField(max_length=255, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"{self.get_transaction_type_display()} of {self.amount} on {self.created_at:%Y-%m-%d}"


class Loan(models.Model):
    """A customer loan: applied for, approved by an admin, then repaid.

    On approval the principal is disbursed into the borrower's account and
    ``total_payable`` (principal + simple interest) is locked in. Repayments
    chip away at ``amount_repaid`` until the loan is paid off.
    """

    class Status(models.TextChoices):
        PENDING = "pending", "Pending review"
        ACTIVE = "active", "Active"
        REJECTED = "rejected", "Rejected"
        PAID = "paid", "Paid off"

    borrower = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="loans"
    )
    account = models.ForeignKey(
        Account, on_delete=models.CASCADE, related_name="loans"
    )
    principal = models.DecimalField(max_digits=14, decimal_places=2)
    annual_rate = models.DecimalField(
        max_digits=5, decimal_places=2, default=Decimal("0.00")
    )
    term_months = models.PositiveIntegerField()
    purpose = models.CharField(max_length=255, blank=True)
    status = models.CharField(
        max_length=10, choices=Status.choices, default=Status.PENDING
    )
    total_payable = models.DecimalField(
        max_digits=14, decimal_places=2, default=Decimal("0.00")
    )
    amount_repaid = models.DecimalField(
        max_digits=14, decimal_places=2, default=Decimal("0.00")
    )
    created_at = models.DateTimeField(auto_now_add=True)
    decided_at = models.DateTimeField(null=True, blank=True)
    decided_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="loan_decisions",
    )

    class Meta:
        ordering = ["-created_at"]

    def price(self, annual_rate: Decimal) -> None:
        """Lock in the interest rate and compute the total repayable amount.

        Uses simple interest: interest = principal x rate x years.
        """
        self.annual_rate = Decimal(annual_rate)
        years = Decimal(self.term_months) / Decimal(12)
        interest = (self.principal * self.annual_rate / Decimal(100) * years)
        self.total_payable = (self.principal + interest).quantize(Decimal("0.01"))

    @property
    def outstanding(self) -> Decimal:
        return (self.total_payable - self.amount_repaid).quantize(Decimal("0.01"))

    @property
    def monthly_payment(self) -> Decimal:
        if not self.term_months or not self.total_payable:
            return Decimal("0.00")
        return (self.total_payable / self.term_months).quantize(Decimal("0.01"))

    @property
    def progress_pct(self) -> float:
        if not self.total_payable:
            return 0.0
        return float(self.amount_repaid / self.total_payable * 100)

    def __str__(self) -> str:
        return f"Loan of {self.principal} for {self.borrower.username} ({self.get_status_display()})"


def luhn_valid(number: str) -> bool:
    """Validate a card number with the Luhn checksum."""
    total = 0
    for i, ch in enumerate(reversed(number)):
        d = int(ch)
        if i % 2 == 1:  # double every second digit from the right
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


class Card(models.Model):
    """A debit or credit card linked to an account.

    Note: card numbers are Luhn-valid *synthetic* demo values. A real system
    would tokenise the PAN and never store the CVV in plaintext — see the
    README. Here we keep it simple and mask the number by default in the UI.
    """

    class Type(models.TextChoices):
        DEBIT = "debit", "Debit"
        CREDIT = "credit", "Credit"

    class Status(models.TextChoices):
        ACTIVE = "active", "Active"
        FROZEN = "frozen", "Frozen"

    account = models.ForeignKey(
        Account, on_delete=models.CASCADE, related_name="cards"
    )
    card_type = models.CharField(max_length=6, choices=Type.choices)
    card_number = models.CharField(max_length=16, unique=True, editable=False)
    expiry_month = models.PositiveSmallIntegerField()
    expiry_year = models.PositiveSmallIntegerField()
    cvv = models.CharField(max_length=4)
    status = models.CharField(
        max_length=6, choices=Status.choices, default=Status.ACTIVE
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def save(self, *args, **kwargs):
        if not self.card_number:
            self.card_number = self._generate_card_number()
        if not self.expiry_month:
            now = timezone.now()
            self.expiry_month = now.month
            self.expiry_year = now.year + 4  # cards valid ~4 years
        if not self.cvv:
            self.cvv = f"{secrets.randbelow(1000):03d}"
        super().save(*args, **kwargs)

    @staticmethod
    def _generate_card_number() -> str:
        while True:
            payload = "4" + "".join(str(secrets.randbelow(10)) for _ in range(14))
            number = payload + str(Card._luhn_check_digit(payload))
            if not Card.objects.filter(card_number=number).exists():
                return number

    @staticmethod
    def _luhn_check_digit(payload: str) -> int:
        total = 0
        for i, ch in enumerate(reversed(payload)):
            d = int(ch)
            if i % 2 == 0:  # positions that become "doubled" once check digit is appended
                d *= 2
                if d > 9:
                    d -= 9
            total += d
        return (10 - (total % 10)) % 10

    @property
    def masked_number(self) -> str:
        return "•••• •••• •••• " + self.card_number[-4:]

    @property
    def formatted_number(self) -> str:
        return " ".join(self.card_number[i:i + 4] for i in range(0, 16, 4))

    @property
    def expiry_display(self) -> str:
        return f"{self.expiry_month:02d}/{str(self.expiry_year)[-2:]}"

    @property
    def is_active(self) -> bool:
        return self.status == self.Status.ACTIVE

    def __str__(self) -> str:
        return f"{self.get_card_type_display()} card {self.masked_number} ({self.account.account_number})"


class RecoveryCode(models.Model):
    """A single-use backup code for signing in when the authenticator is lost.

    Only the salted hash is stored; the plaintext is shown to the user once at
    generation time. A code is "spent" when ``used_at`` is set.
    """

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="recovery_codes",
    )
    code_hash = models.CharField(max_length=128)
    used_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at"]

    @property
    def is_used(self) -> bool:
        return self.used_at is not None

    def __str__(self) -> str:
        state = "used" if self.is_used else "active"
        return f"Recovery code for {self.user.username} ({state})"


class Beneficiary(models.Model):
    """A saved payee (another account number) for quick, repeat transfers."""

    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="beneficiaries",
    )
    nickname = models.CharField(max_length=50)
    account_number = models.CharField(max_length=12)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["nickname"]
        unique_together = ("owner", "account_number")
        verbose_name_plural = "beneficiaries"

    def __str__(self) -> str:
        return f"{self.nickname} ({self.account_number})"


class ScheduledTransfer(models.Model):
    """A future-dated or recurring transfer, executed by a scheduled command."""

    class Frequency(models.TextChoices):
        ONCE = "once", "One-off"
        DAILY = "daily", "Daily"
        WEEKLY = "weekly", "Weekly"
        MONTHLY = "monthly", "Monthly"

    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="scheduled_transfers",
    )
    account = models.ForeignKey(
        Account, on_delete=models.CASCADE, related_name="scheduled_transfers"
    )
    receiver_account_number = models.CharField(max_length=12)
    amount = models.DecimalField(max_digits=14, decimal_places=2)
    frequency = models.CharField(max_length=8, choices=Frequency.choices)
    next_run = models.DateField()
    active = models.BooleanField(default=True)
    last_run = models.DateField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["next_run"]

    def next_occurrence(self, after: date) -> date:
        """Return the next run date after ``after`` for this frequency."""
        if self.frequency == self.Frequency.DAILY:
            return after + timedelta(days=1)
        if self.frequency == self.Frequency.WEEKLY:
            return after + timedelta(weeks=1)
        if self.frequency == self.Frequency.MONTHLY:
            month = after.month + 1
            year = after.year + (month - 1) // 12
            month = (month - 1) % 12 + 1
            day = min(after.day, calendar.monthrange(year, month)[1])
            return date(year, month, day)
        return after  # ONCE — no next occurrence

    def __str__(self) -> str:
        return f"{self.get_frequency_display()} ${self.amount} to {self.receiver_account_number}"


class BillPayment(models.Model):
    """A payment made to a biller (utility, telecom, …) from an account."""

    BILLERS = [
        ("electricity", "Electricity"),
        ("water", "Water"),
        ("internet", "Internet"),
        ("mobile", "Mobile"),
        ("gas", "Gas"),
        ("tv", "TV / Streaming"),
    ]

    account = models.ForeignKey(
        Account, on_delete=models.CASCADE, related_name="bill_payments"
    )
    biller = models.CharField(max_length=20, choices=BILLERS)
    customer_reference = models.CharField(max_length=50)
    amount = models.DecimalField(max_digits=14, decimal_places=2)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"{self.get_biller_display()} — ${self.amount}"
