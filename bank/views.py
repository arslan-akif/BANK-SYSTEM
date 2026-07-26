"""Views for the Zaiham Bank Management System.

Customer-facing views cover registration, the dashboard and the three money
operations (deposit / withdraw / transfer). Admin views provide a lightweight
back-office for managing users, accounts and transactions.

Money operations run inside ``transaction.atomic()`` and lock the affected
account rows with ``select_for_update()`` so two concurrent requests can't
race and corrupt a balance.
"""

import csv
from datetime import timedelta
from decimal import Decimal
from functools import wraps
from io import BytesIO

import pyotp
from django.contrib import messages
from django.contrib.auth import authenticate, login
from django.contrib.auth.decorators import login_required
from django.db import transaction as db_transaction
from django.db.models import Count, Q, Sum
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.safestring import mark_safe

from django.conf import settings

from .forms import (
    BeneficiaryForm,
    BillPaymentForm,
    DepositForm,
    LoanApplicationForm,
    LoanDecisionForm,
    RegistrationForm,
    RepaymentForm,
    ScheduledTransferForm,
    TransferForm,
    WithdrawForm,
)
from .models import (
    Account,
    Beneficiary,
    BillPayment,
    Card,
    Loan,
    ScheduledTransfer,
    Transaction,
    User,
)
from .services import transfer_funds
from .notifications import (
    send_2fa_status_email,
    send_card_issued_email,
    send_loan_decision_email,
    send_loan_repayment_email,
    send_recovery_code_used_email,
    send_transaction_notification,
    send_welcome_email,
)
from . import ratelimit
from .utils import qr_svg

PENDING_2FA_SESSION_KEY = "pending_2fa_user_id"
LOCKOUT_MESSAGE = (
    "Too many attempts. Please wait a few minutes before trying again."
)


def _client_ip(request):
    return request.META.get("REMOTE_ADDR", "0.0.0.0")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def admin_required(view_func):
    """Allow only bank admins (role=admin or staff) past this point."""

    @wraps(view_func)
    @login_required
    def _wrapped(request, *args, **kwargs):
        if not request.user.is_bank_admin:
            messages.error(request, "You don't have permission to view that page.")
            return redirect("dashboard")
        return view_func(request, *args, **kwargs)

    return _wrapped


def _primary_account(user):
    """Return the user's main account (first one), or None."""
    return user.accounts.order_by("created_at").first()


def _account_transactions(account):
    """All transactions where this account is the sender or receiver."""
    return Transaction.objects.filter(
        Q(sender=account) | Q(receiver=account)
    ).select_related("sender", "receiver")


# ---------------------------------------------------------------------------
# Authentication
# ---------------------------------------------------------------------------
def register(request):
    """Register a new customer and open their first account automatically."""
    if request.user.is_authenticated:
        return redirect("dashboard")

    if request.method == "POST":
        form = RegistrationForm(request.POST)
        if form.is_valid():
            with db_transaction.atomic():
                user = form.save(commit=False)
                user.role = User.Role.CUSTOMER
                user.save()
                Account.objects.create(user=user)
            send_welcome_email(user)
            login(request, user)
            messages.success(
                request, "Welcome to Zaiham Bank! Your account is ready."
            )
            return redirect("dashboard")
    else:
        form = RegistrationForm()

    return render(request, "registration/register.html", {"form": form})


# ---------------------------------------------------------------------------
# Customer
# ---------------------------------------------------------------------------
@login_required
def dashboard(request):
    """Customer home: balance, account info and recent activity."""
    if request.user.is_bank_admin:
        return redirect("admin_dashboard")

    account = _primary_account(request.user)
    recent = _account_transactions(account)[:5] if account else []
    context = {
        "account": account,
        "recent_transactions": recent,
    }
    return render(request, "bank/dashboard.html", context)


@login_required
def account_detail(request):
    """Full details for the customer's account."""
    account = _primary_account(request.user)
    return render(request, "bank/account_detail.html", {"account": account})


@login_required
def deposit(request):
    account = _primary_account(request.user)
    if account is None:
        messages.error(request, "You don't have an account yet.")
        return redirect("dashboard")

    if request.method == "POST":
        form = DepositForm(request.POST)
        if form.is_valid():
            amount = form.cleaned_data["amount"]
            with db_transaction.atomic():
                locked = Account.objects.select_for_update().get(pk=account.pk)
                if not locked.is_active:
                    messages.error(request, "This account is not active.")
                    return redirect("dashboard")
                locked.balance += amount
                locked.save(update_fields=["balance"])
                tx = Transaction.objects.create(
                    receiver=locked,
                    amount=amount,
                    transaction_type=Transaction.Type.DEPOSIT,
                    description="Cash deposit",
                )
                db_transaction.on_commit(
                    lambda: send_transaction_notification(locked, tx, "in")
                )
            messages.success(request, f"Deposited ${amount:,.2f} successfully.")
            return redirect("dashboard")
    else:
        form = DepositForm()

    return render(
        request,
        "bank/transaction_form.html",
        {"form": form, "title": "Deposit Money", "action": "Deposit"},
    )


@login_required
def withdraw(request):
    account = _primary_account(request.user)
    if account is None:
        messages.error(request, "You don't have an account yet.")
        return redirect("dashboard")

    if request.method == "POST":
        form = WithdrawForm(request.POST)
        if form.is_valid():
            amount = form.cleaned_data["amount"]
            with db_transaction.atomic():
                locked = Account.objects.select_for_update().get(pk=account.pk)
                if not locked.is_active:
                    messages.error(request, "This account is not active.")
                    return redirect("dashboard")
                if amount > locked.balance:
                    messages.error(request, "Insufficient balance.")
                    return redirect("withdraw")
                locked.balance -= amount
                locked.save(update_fields=["balance"])
                tx = Transaction.objects.create(
                    sender=locked,
                    amount=amount,
                    transaction_type=Transaction.Type.WITHDRAW,
                    description="Cash withdrawal",
                )
                db_transaction.on_commit(
                    lambda: send_transaction_notification(locked, tx, "out")
                )
            messages.success(request, f"Withdrew ${amount:,.2f} successfully.")
            return redirect("dashboard")
    else:
        form = WithdrawForm()

    return render(
        request,
        "bank/transaction_form.html",
        {"form": form, "title": "Withdraw Money", "action": "Withdraw"},
    )


@login_required
def transfer(request):
    account = _primary_account(request.user)
    if account is None:
        messages.error(request, "You don't have an account yet.")
        return redirect("dashboard")

    if request.method == "POST":
        form = TransferForm(request.POST)
        if form.is_valid():
            amount = form.cleaned_data["amount"]
            receiver_number = form.cleaned_data["receiver_account_number"]
            tx, error = transfer_funds(account, receiver_number, amount)
            if error:
                messages.error(request, error)
                return redirect("transfer")
            messages.success(
                request, f"Transferred ${amount:,.2f} to {receiver_number}."
            )
            return redirect("dashboard")
    else:
        form = TransferForm()

    return render(
        request,
        "bank/transfer.html",
        {"form": form, "beneficiaries": request.user.beneficiaries.all()},
    )


@login_required
def transaction_history(request):
    account = _primary_account(request.user)
    transactions = _account_transactions(account) if account else []
    return render(
        request,
        "bank/history.html",
        {"account": account, "transactions": transactions},
    )


# ---------------------------------------------------------------------------
# Admin panel
# ---------------------------------------------------------------------------
@admin_required
def admin_dashboard(request):
    context = {
        "user_count": User.objects.count(),
        "account_count": Account.objects.count(),
        "transaction_count": Transaction.objects.count(),
        "recent_transactions": Transaction.objects.select_related(
            "sender", "receiver"
        )[:10],
    }
    return render(request, "bank/admin/dashboard.html", context)


@admin_required
def admin_users(request):
    users = User.objects.prefetch_related("accounts").order_by("-date_joined")
    return render(request, "bank/admin/users.html", {"users": users})


@admin_required
def admin_accounts(request):
    accounts = Account.objects.select_related("user").order_by("-created_at")
    return render(request, "bank/admin/accounts.html", {"accounts": accounts})


@admin_required
def admin_transactions(request):
    transactions = Transaction.objects.select_related("sender", "receiver")
    return render(
        request, "bank/admin/transactions.html", {"transactions": transactions}
    )


@admin_required
def admin_toggle_account_status(request, account_id):
    """Cycle an account between Active and Frozen (POST only)."""
    if request.method != "POST":
        return redirect("admin_accounts")

    account = get_object_or_404(Account, pk=account_id)
    if account.status == Account.Status.ACTIVE:
        account.status = Account.Status.FROZEN
    else:
        account.status = Account.Status.ACTIVE
    account.save(update_fields=["status"])
    messages.success(
        request,
        f"Account {account.account_number} is now {account.get_status_display()}.",
    )
    return redirect("admin_accounts")


# ---------------------------------------------------------------------------
# Login flow with optional two-factor authentication
# ---------------------------------------------------------------------------
def _safe_redirect_target(request, next_url, fallback):
    """Return ``next_url`` only if it's a safe local path, else ``fallback``."""
    if next_url and url_has_allowed_host_and_scheme(
        next_url,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return next_url
    return fallback


def login_view(request):
    """Authenticate credentials, then branch to 2FA if the user enabled it."""
    if request.user.is_authenticated:
        return redirect("dashboard")

    next_url = request.GET.get("next", "") or request.POST.get("next", "")

    if request.method == "POST":
        ip = _client_ip(request)
        if ratelimit.is_locked("login", ip):
            messages.error(request, LOCKOUT_MESSAGE)
            return render(request, "registration/login.html", {"next": next_url})

        username = request.POST.get("username", "").strip()
        password = request.POST.get("password", "")
        user = authenticate(request, username=username, password=password)
        if user is None:
            ratelimit.record_failure("login", ip)
            messages.error(request, "Invalid username or password.")
        elif user.two_factor_enabled:
            # Password was correct — clear the counter, then hold the login
            # until the second factor is verified.
            ratelimit.reset("login", ip)
            request.session[PENDING_2FA_SESSION_KEY] = user.pk
            request.session["pending_2fa_next"] = next_url
            return redirect("two_factor_verify")
        else:
            ratelimit.reset("login", ip)
            login(request, user)
            return redirect(_safe_redirect_target(request, next_url, "dashboard"))

    return render(request, "registration/login.html", {"next": next_url})


def two_factor_verify(request):
    """Second step of login: verify a TOTP code from the authenticator app."""
    user_id = request.session.get(PENDING_2FA_SESSION_KEY)
    if not user_id:
        return redirect("login")
    user = get_object_or_404(User, pk=user_id)

    if request.method == "POST":
        ip = _client_ip(request)
        if ratelimit.is_locked("2fa", ip):
            messages.error(request, LOCKOUT_MESSAGE)
            return render(request, "registration/two_factor_verify.html")

        recovery_code = request.POST.get("recovery_code", "").strip()
        code = request.POST.get("code", "")

        used_recovery = False
        if recovery_code:
            verified = user.verify_recovery_code(recovery_code)
            used_recovery = verified
        else:
            verified = user.verify_totp(code)

        if verified:
            ratelimit.reset("2fa", ip)
            next_url = request.session.get("pending_2fa_next", "")
            login(request, user)
            request.session.pop(PENDING_2FA_SESSION_KEY, None)
            request.session.pop("pending_2fa_next", None)
            if used_recovery:
                remaining = user.unused_recovery_code_count
                send_recovery_code_used_email(user, remaining)
                if remaining <= LOW_RECOVERY_CODE_THRESHOLD:
                    messages.warning(
                        request,
                        f"You used a backup code — {remaining} left. "
                        "Generate new codes in Security settings.",
                    )
            return redirect(_safe_redirect_target(request, next_url, "dashboard"))
        ratelimit.record_failure("2fa", ip)
        messages.error(request, "Invalid or expired code. Please try again.")

    return render(request, "registration/two_factor_verify.html")


# ---------------------------------------------------------------------------
# Security settings (enable / disable 2FA)
# ---------------------------------------------------------------------------
SETUP_SECRET_SESSION_KEY = "setup_totp_secret"
LOW_RECOVERY_CODE_THRESHOLD = 3


@login_required
def security_settings(request):
    user = request.user
    if user.two_factor_enabled:
        return render(
            request,
            "bank/security.html",
            {
                "two_factor_enabled": True,
                "recovery_count": user.unused_recovery_code_count,
                "low_recovery": user.unused_recovery_code_count
                <= LOW_RECOVERY_CODE_THRESHOLD,
            },
        )

    # Setup mode: keep one stable secret for the whole setup so the QR the user
    # scans matches the code we later verify, even across page reloads.
    secret = request.session.get(SETUP_SECRET_SESSION_KEY)
    if not secret:
        secret = pyotp.random_base32()
        request.session[SETUP_SECRET_SESSION_KEY] = secret

    user.totp_secret = secret  # in-memory only — not saved until confirmed
    uri = user.get_totp_uri()
    return render(
        request,
        "bank/security.html",
        {
            "two_factor_enabled": False,
            "qr_svg": mark_safe(qr_svg(uri)),
            "secret": secret,
        },
    )


@login_required
def two_factor_enable(request):
    if request.method != "POST":
        return redirect("security_settings")
    user = request.user
    if user.two_factor_enabled:
        return redirect("security_settings")

    secret = request.session.get(SETUP_SECRET_SESSION_KEY)
    code = request.POST.get("code", "")
    if secret and pyotp.TOTP(secret).verify(code.strip(), valid_window=1):
        user.totp_secret = secret
        user.two_factor_enabled = True
        user.save(update_fields=["totp_secret", "two_factor_enabled"])
        request.session.pop(SETUP_SECRET_SESSION_KEY, None)
        send_2fa_status_email(user, enabled=True)
        # Hand the user their backup codes exactly once.
        codes = user.generate_recovery_codes()
        return render(
            request,
            "bank/recovery_codes.html",
            {"codes": codes, "just_enabled": True},
        )
    messages.error(request, "That code didn't match. Please try again.")
    return redirect("security_settings")


@login_required
def two_factor_recovery_regenerate(request):
    """Issue a fresh set of backup codes, invalidating the old ones."""
    if request.method != "POST":
        return redirect("security_settings")
    user = request.user
    if not user.two_factor_enabled:
        return redirect("security_settings")
    codes = user.generate_recovery_codes()
    return render(
        request,
        "bank/recovery_codes.html",
        {"codes": codes, "just_enabled": False},
    )


@login_required
def recovery_codes_pdf(request):
    """Return the just-shown codes as a downloadable PDF.

    The codes are posted back from the (one-time) display page and rendered
    into a PDF in memory — nothing is persisted, so this doesn't reintroduce
    plaintext storage of the codes.
    """
    if request.method != "POST":
        return redirect("security_settings")

    codes = [c.strip()[:40] for c in request.POST.getlist("codes") if c.strip()][:20]

    from reportlab.lib.pagesizes import A4
    from reportlab.lib.units import mm
    from reportlab.pdfgen import canvas

    buffer = BytesIO()
    pdf = canvas.Canvas(buffer, pagesize=A4)
    width, height = A4

    y = height - 30 * mm
    pdf.setFont("Helvetica-Bold", 18)
    pdf.drawString(25 * mm, y, "Zaiham Bank - Backup Recovery Codes")
    y -= 10 * mm
    pdf.setFont("Helvetica", 11)
    pdf.drawString(25 * mm, y, "Keep these somewhere safe. Each code can be used once.")
    y -= 6 * mm
    pdf.drawString(25 * mm, y, f"Generated: {timezone.now():%Y-%m-%d %H:%M} UTC")
    y -= 14 * mm

    pdf.setFont("Courier", 14)
    for code in codes:
        pdf.drawString(30 * mm, y, code)
        y -= 9 * mm

    pdf.setFont("Helvetica-Oblique", 9)
    pdf.drawString(25 * mm, 15 * mm, "Do not share these codes with anyone.")
    pdf.showPage()
    pdf.save()
    buffer.seek(0)

    response = HttpResponse(buffer, content_type="application/pdf")
    response["Content-Disposition"] = (
        'attachment; filename="zaiham-recovery-codes.pdf"'
    )
    return response


@login_required
def two_factor_disable(request):
    if request.method != "POST":
        return redirect("security_settings")
    user = request.user
    user.two_factor_enabled = False
    user.totp_secret = ""
    user.save(update_fields=["two_factor_enabled", "totp_secret"])
    user.recovery_codes.all().delete()  # useless without 2FA — don't leave them around
    send_2fa_status_email(user, enabled=False)
    messages.info(request, "Two-factor authentication has been disabled.")
    return redirect("security_settings")


# ---------------------------------------------------------------------------
# Reports
# ---------------------------------------------------------------------------
_PERIODS = {
    "7d": ("Last 7 days", 7),
    "30d": ("Last 30 days", 30),
    "90d": ("Last 90 days", 90),
}


def _period_start(period):
    entry = _PERIODS.get(period)
    return timezone.now() - timedelta(days=entry[1]) if entry else None


def _zero(value):
    return value if value is not None else Decimal("0.00")


def _summarise(txns, account):
    """Aggregate a customer's transactions into report totals."""
    agg = txns.aggregate(
        deposits=Sum("amount", filter=Q(transaction_type="deposit", receiver=account)),
        withdrawals=Sum(
            "amount", filter=Q(transaction_type="withdraw", sender=account)
        ),
        transfers_in=Sum(
            "amount", filter=Q(transaction_type="transfer", receiver=account)
        ),
        transfers_out=Sum(
            "amount", filter=Q(transaction_type="transfer", sender=account)
        ),
        loans=Sum("amount", filter=Q(transaction_type="loan", receiver=account)),
        repayments=Sum(
            "amount", filter=Q(transaction_type="repayment", sender=account)
        ),
        # Direction-based totals are inherently correct for any type.
        total_in=Sum("amount", filter=Q(receiver=account)),
        total_out=Sum("amount", filter=Q(sender=account)),
    )
    deposits = _zero(agg["deposits"])
    withdrawals = _zero(agg["withdrawals"])
    transfers_in = _zero(agg["transfers_in"])
    transfers_out = _zero(agg["transfers_out"])
    loans = _zero(agg["loans"])
    repayments = _zero(agg["repayments"])

    money_in = _zero(agg["total_in"])
    money_out = _zero(agg["total_out"])
    # For the little bar chart: each category as a % of the largest one.
    categories = [
        ("Deposits", deposits, "#16a34a"),
        ("Withdrawals", withdrawals, "#dc2626"),
        ("Transfers in", transfers_in, "#0ea5e9"),
        ("Transfers out", transfers_out, "#f59e0b"),
        ("Loans received", loans, "#8b5cf6"),
        ("Loan repayments", repayments, "#d97706"),
    ]
    largest = max((amount for _, amount, _ in categories), default=Decimal("0"))
    bars = [
        {
            "label": label,
            "amount": amount,
            "color": color,
            "pct": float(amount / largest * 100) if largest else 0,
        }
        for label, amount, color in categories
        if amount > 0
    ]
    return {
        "deposits": deposits,
        "withdrawals": withdrawals,
        "transfers_in": transfers_in,
        "transfers_out": transfers_out,
        "loans": loans,
        "repayments": repayments,
        "money_in": money_in,
        "money_out": money_out,
        "net": money_in - money_out,
        "count": txns.count(),
        "bars": bars,
    }


@login_required
def reports(request):
    """Customer financial report with an optional time window."""
    account = _primary_account(request.user)
    txns = (
        _account_transactions(account) if account else Transaction.objects.none()
    )
    period = request.GET.get("period", "all")
    start = _period_start(period)
    if start:
        txns = txns.filter(created_at__gte=start)

    context = {
        "account": account,
        "summary": _summarise(txns, account),
        "period": period,
        "period_label": _PERIODS.get(period, ("All time", None))[0],
        "periods": _PERIODS,
        "transactions": txns[:50],
    }
    return render(request, "bank/reports.html", context)


@login_required
def reports_csv(request):
    """Download the customer's full statement as CSV."""
    account = _primary_account(request.user)
    txns = _account_transactions(account) if account else Transaction.objects.none()

    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = 'attachment; filename="zaiham_statement.csv"'
    writer = csv.writer(response)
    writer.writerow(["Date", "Type", "Direction", "Counterparty", "Amount", "Status"])
    for tx in txns:
        incoming = account and tx.receiver_id == account.id
        if tx.transaction_type == "transfer":
            counterparty = (
                tx.sender.account_number
                if incoming and tx.sender
                else (tx.receiver.account_number if tx.receiver else "")
            )
        else:
            counterparty = ""
        signed = tx.amount if incoming else -tx.amount
        writer.writerow(
            [
                tx.created_at.strftime("%Y-%m-%d %H:%M"),
                tx.get_transaction_type_display(),
                "IN" if incoming else "OUT",
                counterparty,
                f"{signed:.2f}",
                tx.get_status_display(),
            ]
        )
    return response


@admin_required
def admin_reports(request):
    """System-wide report for admins."""
    totals = Transaction.objects.aggregate(
        volume=Sum("amount"), count=Count("id")
    )
    by_type = list(
        Transaction.objects.values("transaction_type")
        .annotate(total=Sum("amount"), count=Count("id"))
        .order_by("-total")
    )
    largest = max((row["total"] for row in by_type), default=Decimal("0")) or Decimal("0")
    for row in by_type:
        row["label"] = row["transaction_type"].title()
        row["pct"] = float(row["total"] / largest * 100) if largest else 0

    context = {
        "total_volume": _zero(totals["volume"]),
        "total_count": totals["count"] or 0,
        "total_on_deposit": _zero(
            Account.objects.aggregate(total=Sum("balance"))["total"]
        ),
        "by_type": by_type,
        "top_accounts": Account.objects.select_related("user").order_by("-balance")[:5],
        "frozen_count": Account.objects.filter(
            status=Account.Status.FROZEN
        ).count(),
        "loans_outstanding": _zero(
            Loan.objects.filter(status=Loan.Status.ACTIVE).aggregate(
                total=Sum("total_payable") - Sum("amount_repaid")
            )["total"]
        ),
    }
    return render(request, "bank/admin/reports.html", context)


# ---------------------------------------------------------------------------
# Loans
# ---------------------------------------------------------------------------
@login_required
def loans(request):
    """List the customer's loans and let them apply for a new one."""
    account = _primary_account(request.user)
    if request.method == "POST":
        form = LoanApplicationForm(request.POST)
        if account is None:
            messages.error(request, "You need an account before applying for a loan.")
            return redirect("dashboard")
        if form.is_valid():
            Loan.objects.create(
                borrower=request.user,
                account=account,
                principal=form.cleaned_data["principal"],
                term_months=form.cleaned_data["term_months"],
                purpose=form.cleaned_data["purpose"],
            )
            messages.success(
                request, "Loan application submitted. We'll review it shortly."
            )
            return redirect("loans")
    else:
        form = LoanApplicationForm()

    return render(
        request,
        "bank/loans.html",
        {
            "form": form,
            "loans": request.user.loans.all(),
            "default_rate": settings.DEFAULT_LOAN_ANNUAL_RATE,
        },
    )


@login_required
def loan_detail(request, loan_id):
    """Loan details plus a repayment form for active loans."""
    loan = get_object_or_404(Loan, pk=loan_id, borrower=request.user)

    if request.method == "POST":
        form = RepaymentForm(request.POST)
        if loan.status != Loan.Status.ACTIVE:
            messages.error(request, "This loan is not open for repayment.")
            return redirect("loan_detail", loan_id=loan.id)
        if form.is_valid():
            amount = form.cleaned_data["amount"]
            error = _repay_loan(loan, amount)
            if error:
                messages.error(request, error)
            else:
                loan.refresh_from_db()
                paid_off = loan.status == Loan.Status.PAID
                send_loan_repayment_email(loan, amount, paid_off)
                messages.success(
                    request,
                    "Loan paid off in full!" if paid_off
                    else f"Repayment of ${amount:,.2f} received.",
                )
            return redirect("loan_detail", loan_id=loan.id)
    else:
        form = RepaymentForm()

    return render(request, "bank/loan_detail.html", {"loan": loan, "form": form})


def _repay_loan(loan, amount):
    """Move ``amount`` from the borrower's account toward the loan.

    Returns an error message string, or None on success. Runs atomically with
    the account row locked so the balance can't be raced.
    """
    with db_transaction.atomic():
        account = Account.objects.select_for_update().get(pk=loan.account_id)
        locked_loan = Loan.objects.select_for_update().get(pk=loan.pk)
        if locked_loan.status != Loan.Status.ACTIVE:
            return "This loan is not open for repayment."
        if not account.is_active:
            return "Your account is not active."
        # Never take more than what's still owed.
        payment = min(amount, locked_loan.outstanding)
        if payment <= 0:
            return "There is nothing left to repay."
        if payment > account.balance:
            return "Insufficient balance for this repayment."

        account.balance -= payment
        account.save(update_fields=["balance"])
        locked_loan.amount_repaid += payment
        if locked_loan.outstanding <= 0:
            locked_loan.status = Loan.Status.PAID
        locked_loan.save(update_fields=["amount_repaid", "status"])
        Transaction.objects.create(
            sender=account,
            amount=payment,
            transaction_type=Transaction.Type.REPAYMENT,
            description=f"Loan repayment (#{locked_loan.pk})",
        )
    return None


@admin_required
def admin_loans(request):
    loans_qs = Loan.objects.select_related("borrower", "account").all()
    return render(
        request,
        "bank/admin/loans.html",
        {
            "pending": loans_qs.filter(status=Loan.Status.PENDING),
            "others": loans_qs.exclude(status=Loan.Status.PENDING),
            "decision_form": LoanDecisionForm(
                initial={"annual_rate": settings.DEFAULT_LOAN_ANNUAL_RATE}
            ),
        },
    )


@admin_required
def admin_loan_decide(request, loan_id):
    """Approve (and disburse) or reject a pending loan application."""
    if request.method != "POST":
        return redirect("admin_loans")

    loan = get_object_or_404(Loan, pk=loan_id)
    if loan.status != Loan.Status.PENDING:
        messages.error(request, "This loan has already been decided.")
        return redirect("admin_loans")

    action = request.POST.get("action")
    if action == "reject":
        loan.status = Loan.Status.REJECTED
        loan.decided_at = timezone.now()
        loan.decided_by = request.user
        loan.save(update_fields=["status", "decided_at", "decided_by"])
        send_loan_decision_email(loan)
        messages.info(request, "Loan application rejected.")
        return redirect("admin_loans")

    form = LoanDecisionForm(request.POST)
    if not form.is_valid():
        messages.error(request, "Enter a valid interest rate to approve.")
        return redirect("admin_loans")

    # Approve: price the loan and disburse the principal into the account.
    with db_transaction.atomic():
        locked_loan = Loan.objects.select_for_update().get(pk=loan.pk)
        if locked_loan.status != Loan.Status.PENDING:
            messages.error(request, "This loan has already been decided.")
            return redirect("admin_loans")
        account = Account.objects.select_for_update().get(pk=locked_loan.account_id)

        locked_loan.price(form.cleaned_data["annual_rate"])
        locked_loan.status = Loan.Status.ACTIVE
        locked_loan.decided_at = timezone.now()
        locked_loan.decided_by = request.user
        locked_loan.save(
            update_fields=[
                "annual_rate",
                "total_payable",
                "status",
                "decided_at",
                "decided_by",
            ]
        )
        account.balance += locked_loan.principal
        account.save(update_fields=["balance"])
        Transaction.objects.create(
            receiver=account,
            amount=locked_loan.principal,
            transaction_type=Transaction.Type.LOAN,
            description=f"Loan disbursement (#{locked_loan.pk})",
        )
        db_transaction.on_commit(lambda: send_loan_decision_email(locked_loan))

    messages.success(
        request,
        f"Loan approved — ${loan.principal:,.2f} disbursed to {account.account_number}.",
    )
    return redirect("admin_loans")


# ---------------------------------------------------------------------------
# Cards
# ---------------------------------------------------------------------------
@login_required
def cards(request):
    """List the customer's cards and issue new debit/credit cards."""
    account = _primary_account(request.user)

    if request.method == "POST":
        if account is None:
            messages.error(request, "You need an account before requesting a card.")
            return redirect("dashboard")
        card_type = request.POST.get("card_type")
        if card_type not in Card.Type.values:
            messages.error(request, "Choose a valid card type.")
            return redirect("cards")
        card = Card.objects.create(account=account, card_type=card_type)
        send_card_issued_email(card)
        messages.success(
            request, f"Your new {card.get_card_type_display().lower()} card is ready."
        )
        return redirect("cards")

    return render(
        request,
        "bank/cards.html",
        {"account": account, "cards": account.cards.all() if account else []},
    )


@login_required
def card_toggle(request, card_id):
    """Freeze or unfreeze one of the customer's own cards (POST only)."""
    if request.method != "POST":
        return redirect("cards")
    card = get_object_or_404(Card, pk=card_id, account__user=request.user)
    if card.status == Card.Status.ACTIVE:
        card.status = Card.Status.FROZEN
        msg = "Card frozen."
    else:
        card.status = Card.Status.ACTIVE
        msg = "Card unfrozen."
    card.save(update_fields=["status"])
    messages.success(request, msg)
    return redirect("cards")


@admin_required
def admin_cards(request):
    cards_qs = Card.objects.select_related("account", "account__user").all()
    return render(request, "bank/admin/cards.html", {"cards": cards_qs})


# ---------------------------------------------------------------------------
# Beneficiaries
# ---------------------------------------------------------------------------
@login_required
def beneficiaries(request):
    """List and add saved payees."""
    if request.method == "POST":
        form = BeneficiaryForm(request.POST)
        if form.is_valid():
            number = form.cleaned_data["account_number"]
            if request.user.beneficiaries.filter(account_number=number).exists():
                messages.info(request, "That payee is already saved.")
            else:
                Beneficiary.objects.create(
                    owner=request.user,
                    nickname=form.cleaned_data["nickname"],
                    account_number=number,
                )
                messages.success(request, "Beneficiary saved.")
            return redirect("beneficiaries")
    else:
        form = BeneficiaryForm()

    return render(
        request,
        "bank/beneficiaries.html",
        {"form": form, "beneficiaries": request.user.beneficiaries.all()},
    )


@login_required
def beneficiary_delete(request, pk):
    if request.method == "POST":
        get_object_or_404(Beneficiary, pk=pk, owner=request.user).delete()
        messages.success(request, "Beneficiary removed.")
    return redirect("beneficiaries")


# ---------------------------------------------------------------------------
# Scheduled / recurring transfers
# ---------------------------------------------------------------------------
@login_required
def scheduled_transfers(request):
    account = _primary_account(request.user)
    if request.method == "POST":
        form = ScheduledTransferForm(request.POST)
        if account is None:
            messages.error(request, "You need an account first.")
            return redirect("dashboard")
        if form.is_valid():
            ScheduledTransfer.objects.create(
                owner=request.user,
                account=account,
                receiver_account_number=form.cleaned_data["receiver_account_number"],
                amount=form.cleaned_data["amount"],
                frequency=form.cleaned_data["frequency"],
                next_run=form.cleaned_data["start_date"],
            )
            messages.success(request, "Scheduled transfer created.")
            return redirect("scheduled_transfers")
    else:
        form = ScheduledTransferForm()

    return render(
        request,
        "bank/scheduled_transfers.html",
        {"form": form, "schedules": request.user.scheduled_transfers.all()},
    )


@login_required
def scheduled_transfer_cancel(request, pk):
    if request.method == "POST":
        schedule = get_object_or_404(
            ScheduledTransfer, pk=pk, owner=request.user
        )
        schedule.active = False
        schedule.save(update_fields=["active"])
        messages.success(request, "Scheduled transfer cancelled.")
    return redirect("scheduled_transfers")


# ---------------------------------------------------------------------------
# Bill payments
# ---------------------------------------------------------------------------
@login_required
def bills(request):
    account = _primary_account(request.user)
    if request.method == "POST":
        form = BillPaymentForm(request.POST)
        if account is None:
            messages.error(request, "You need an account first.")
            return redirect("dashboard")
        if form.is_valid():
            amount = form.cleaned_data["amount"]
            biller = form.cleaned_data["biller"]
            error = _pay_bill(
                account, biller, form.cleaned_data["customer_reference"], amount
            )
            if error:
                messages.error(request, error)
            else:
                messages.success(request, f"Paid ${amount:,.2f} to {biller.title()}.")
            return redirect("bills")
    else:
        form = BillPaymentForm()

    payments = account.bill_payments.all() if account else []
    return render(
        request,
        "bank/bills.html",
        {"form": form, "payments": payments, "account": account},
    )


def _pay_bill(account, biller, reference, amount):
    """Debit the account and record a bill payment. Returns an error or None."""
    with db_transaction.atomic():
        locked = Account.objects.select_for_update().get(pk=account.pk)
        if not locked.is_active:
            return "Your account is not active."
        if amount > locked.balance:
            return "Insufficient balance for this payment."
        locked.balance -= amount
        locked.save(update_fields=["balance"])
        BillPayment.objects.create(
            account=locked,
            biller=biller,
            customer_reference=reference,
            amount=amount,
        )
        tx = Transaction.objects.create(
            sender=locked,
            amount=amount,
            transaction_type=Transaction.Type.BILL,
            description=f"Bill payment: {biller.title()}",
        )
        db_transaction.on_commit(
            lambda: send_transaction_notification(locked, tx, "out")
        )
    return None


# ---------------------------------------------------------------------------
# PDF account statement
# ---------------------------------------------------------------------------
@login_required
def statement_pdf(request):
    """Generate a PDF account statement for the selected period."""
    account = _primary_account(request.user)
    if account is None:
        messages.error(request, "You don't have an account yet.")
        return redirect("dashboard")

    period = request.GET.get("period", "30d")
    start = _period_start(period)
    txns = _account_transactions(account)
    if start:
        txns = txns.filter(created_at__gte=start)
    txns = list(txns)

    # Opening balance = current balance minus the net effect of this period.
    net = sum(
        (t.amount if t.receiver_id == account.id else -t.amount) for t in txns
    ) or Decimal("0.00")
    closing = account.balance
    opening = closing - net

    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import (
        Paragraph,
        SimpleDocTemplate,
        Spacer,
        Table,
        TableStyle,
    )

    buffer = BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=A4, title="Zaiham Bank statement")
    styles = getSampleStyleSheet()
    story = [
        Paragraph("Zaiham Bank — Account Statement", styles["Title"]),
        Spacer(1, 6),
        Paragraph(
            f"Account holder: {account.user.get_full_name() or account.user.username}<br/>"
            f"Account number: {account.account_number}<br/>"
            f"Period: {_PERIODS.get(period, ('All time', None))[0]}<br/>"
            f"Generated: {timezone.now():%Y-%m-%d %H:%M} UTC",
            styles["Normal"],
        ),
        Spacer(1, 10),
        Paragraph(
            f"Opening balance: ${opening:,.2f} &nbsp;&nbsp; "
            f"Closing balance: ${closing:,.2f}",
            styles["Normal"],
        ),
        Spacer(1, 12),
    ]

    data = [["Date", "Type", "Direction", "Amount"]]
    for t in txns:
        incoming = t.receiver_id == account.id
        signed = t.amount if incoming else -t.amount
        data.append(
            [
                t.created_at.strftime("%Y-%m-%d %H:%M"),
                t.get_transaction_type_display(),
                "IN" if incoming else "OUT",
                f"${signed:,.2f}",
            ]
        )
    if len(data) == 1:
        data.append(["—", "No transactions in this period", "", ""])

    table = Table(data, colWidths=[38 * mm, 55 * mm, 25 * mm, 35 * mm])
    table.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#0f766e")),
                ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                ("FONTSIZE", (0, 0), (-1, -1), 9),
                ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#f1f5f9")]),
                ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#e2e8f0")),
                ("ALIGN", (3, 0), (3, -1), "RIGHT"),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("TOPPADDING", (0, 0), (-1, -1), 5),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
            ]
        )
    )
    story.append(table)
    doc.build(story)
    buffer.seek(0)

    response = HttpResponse(buffer, content_type="application/pdf")
    response["Content-Disposition"] = 'attachment; filename="zaiham-statement.pdf"'
    return response
