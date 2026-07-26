"""Tests for the Zaiham Bank Management System.

These focus on the parts where correctness actually matters: money moving in,
out and across accounts, balance integrity, and admin access control.
"""

from datetime import timedelta
from decimal import Decimal

import pyotp
from django.core import mail
from django.core.cache import cache
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .models import (
    Account,
    Beneficiary,
    BillPayment,
    Card,
    Loan,
    RecoveryCode,
    ScheduledTransfer,
    Transaction,
    User,
    luhn_valid,
)


class ModelTests(TestCase):
    def test_account_number_is_unique_and_12_digits(self):
        u1 = User.objects.create_user("u1", password="x")
        u2 = User.objects.create_user("u2", password="x")
        a1 = Account.objects.create(user=u1)
        a2 = Account.objects.create(user=u2)
        self.assertEqual(len(a1.account_number), 12)
        self.assertTrue(a1.account_number.isdigit())
        self.assertNotEqual(a1.account_number, a2.account_number)

    def test_admin_role_flag(self):
        customer = User.objects.create_user("c", password="x")
        admin = User.objects.create_user("a", password="x", role=User.Role.ADMIN)
        self.assertFalse(customer.is_bank_admin)
        self.assertTrue(admin.is_bank_admin)


class RegistrationTests(TestCase):
    def test_registration_creates_user_and_account(self):
        resp = self.client.post(
            reverse("register"),
            {
                "username": "newbie",
                "first_name": "New Bie",
                "email": "newbie@example.com",
                "password1": "SuperSecret123",
                "password2": "SuperSecret123",
            },
        )
        self.assertRedirects(resp, reverse("dashboard"))
        user = User.objects.get(username="newbie")
        self.assertEqual(user.role, User.Role.CUSTOMER)
        self.assertEqual(user.accounts.count(), 1)
        self.assertEqual(user.accounts.first().balance, Decimal("0.00"))

    def test_duplicate_email_rejected(self):
        User.objects.create_user("existing", email="taken@example.com", password="x")
        resp = self.client.post(
            reverse("register"),
            {
                "username": "another",
                "first_name": "A",
                "email": "taken@example.com",
                "password1": "SuperSecret123",
                "password2": "SuperSecret123",
            },
        )
        self.assertEqual(resp.status_code, 200)  # re-rendered with errors
        self.assertFalse(User.objects.filter(username="another").exists())


class MoneyFlowTests(TestCase):
    def setUp(self):
        self.alice = User.objects.create_user("alice", password="pw")
        self.bob = User.objects.create_user("bob", password="pw")
        self.alice_acc = Account.objects.create(user=self.alice)
        self.bob_acc = Account.objects.create(user=self.bob)

    def _login_alice(self):
        self.client.login(username="alice", password="pw")

    def test_deposit_increases_balance_and_logs(self):
        self._login_alice()
        self.client.post(reverse("deposit"), {"amount": "100.00"})
        self.alice_acc.refresh_from_db()
        self.assertEqual(self.alice_acc.balance, Decimal("100.00"))
        self.assertEqual(
            Transaction.objects.filter(
                receiver=self.alice_acc,
                transaction_type=Transaction.Type.DEPOSIT,
            ).count(),
            1,
        )

    def test_withdraw_respects_balance(self):
        self._login_alice()
        self.alice_acc.balance = Decimal("50.00")
        self.alice_acc.save()
        # Over-withdraw is blocked.
        self.client.post(reverse("withdraw"), {"amount": "80.00"})
        self.alice_acc.refresh_from_db()
        self.assertEqual(self.alice_acc.balance, Decimal("50.00"))
        # Valid withdraw works.
        self.client.post(reverse("withdraw"), {"amount": "30.00"})
        self.alice_acc.refresh_from_db()
        self.assertEqual(self.alice_acc.balance, Decimal("20.00"))

    def test_transfer_moves_money_between_accounts(self):
        self._login_alice()
        self.alice_acc.balance = Decimal("200.00")
        self.alice_acc.save()
        self.client.post(
            reverse("transfer"),
            {
                "receiver_account_number": self.bob_acc.account_number,
                "amount": "75.00",
            },
        )
        self.alice_acc.refresh_from_db()
        self.bob_acc.refresh_from_db()
        self.assertEqual(self.alice_acc.balance, Decimal("125.00"))
        self.assertEqual(self.bob_acc.balance, Decimal("75.00"))
        self.assertTrue(
            Transaction.objects.filter(
                sender=self.alice_acc,
                receiver=self.bob_acc,
                transaction_type=Transaction.Type.TRANSFER,
            ).exists()
        )

    def test_cannot_transfer_to_self(self):
        self._login_alice()
        self.alice_acc.balance = Decimal("100.00")
        self.alice_acc.save()
        self.client.post(
            reverse("transfer"),
            {
                "receiver_account_number": self.alice_acc.account_number,
                "amount": "10.00",
            },
        )
        self.alice_acc.refresh_from_db()
        self.assertEqual(self.alice_acc.balance, Decimal("100.00"))

    def test_transfer_blocked_on_insufficient_funds(self):
        self._login_alice()
        self.client.post(
            reverse("transfer"),
            {
                "receiver_account_number": self.bob_acc.account_number,
                "amount": "10.00",
            },
        )
        self.alice_acc.refresh_from_db()
        self.bob_acc.refresh_from_db()
        self.assertEqual(self.alice_acc.balance, Decimal("0.00"))
        self.assertEqual(self.bob_acc.balance, Decimal("0.00"))


class AccessControlTests(TestCase):
    def setUp(self):
        self.customer = User.objects.create_user("cust", password="pw")
        Account.objects.create(user=self.customer)
        self.admin = User.objects.create_user(
            "boss", password="pw", role=User.Role.ADMIN, is_staff=True
        )

    def test_login_required_for_dashboard(self):
        resp = self.client.get(reverse("dashboard"))
        self.assertEqual(resp.status_code, 302)
        self.assertIn(reverse("login"), resp.url)

    def test_customer_cannot_access_admin_panel(self):
        self.client.login(username="cust", password="pw")
        resp = self.client.get(reverse("admin_dashboard"))
        self.assertRedirects(resp, reverse("dashboard"))

    def test_admin_can_access_admin_panel(self):
        self.client.login(username="boss", password="pw")
        resp = self.client.get(reverse("admin_dashboard"))
        self.assertEqual(resp.status_code, 200)

    def test_admin_can_freeze_account(self):
        self.client.login(username="boss", password="pw")
        account = Account.objects.create(user=self.customer)
        self.client.post(
            reverse("admin_toggle_account_status", args=[account.id])
        )
        account.refresh_from_db()
        self.assertEqual(account.status, Account.Status.FROZEN)

    def test_frozen_account_cannot_deposit(self):
        self.client.login(username="cust", password="pw")
        acc = self.customer.accounts.first()
        acc.status = Account.Status.FROZEN
        acc.save()
        self.client.post(reverse("deposit"), {"amount": "100.00"})
        acc.refresh_from_db()
        self.assertEqual(acc.balance, Decimal("0.00"))


class EmailNotificationTests(TestCase):
    def test_welcome_email_on_registration(self):
        self.client.post(
            reverse("register"),
            {
                "username": "mailme",
                "first_name": "Mail Me",
                "email": "mailme@example.com",
                "password1": "SuperSecret123",
                "password2": "SuperSecret123",
            },
        )
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("Welcome", mail.outbox[0].subject)
        self.assertEqual(mail.outbox[0].to, ["mailme@example.com"])

    def test_deposit_sends_notification_on_commit(self):
        user = User.objects.create_user(
            "dep", email="dep@example.com", password="pw"
        )
        Account.objects.create(user=user)
        self.client.login(username="dep", password="pw")
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(reverse("deposit"), {"amount": "50.00"})
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("transaction alert", mail.outbox[0].subject.lower())

    def test_transfer_notifies_both_parties(self):
        a = User.objects.create_user("a", email="a@example.com", password="pw")
        b = User.objects.create_user("b", email="b@example.com", password="pw")
        a_acc = Account.objects.create(user=a, balance=Decimal("100.00"))
        b_acc = Account.objects.create(user=b)
        self.client.login(username="a", password="pw")
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(
                reverse("transfer"),
                {"receiver_account_number": b_acc.account_number, "amount": "40.00"},
            )
        recipients = {addr for m in mail.outbox for addr in m.to}
        self.assertEqual(recipients, {"a@example.com", "b@example.com"})


class TwoFactorTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            "tfa", email="tfa@example.com", password="pw"
        )
        Account.objects.create(user=self.user)

    def test_enable_2fa_flow(self):
        self.client.login(username="tfa", password="pw")
        # GET seeds a setup secret into the session.
        self.client.get(reverse("security_settings"))
        secret = self.client.session["setup_totp_secret"]
        code = pyotp.TOTP(secret).now()
        self.client.post(reverse("two_factor_enable"), {"code": code})
        self.user.refresh_from_db()
        self.assertTrue(self.user.two_factor_enabled)
        self.assertEqual(self.user.totp_secret, secret)

    def test_enable_2fa_rejects_bad_code(self):
        self.client.login(username="tfa", password="pw")
        self.client.get(reverse("security_settings"))
        self.client.post(reverse("two_factor_enable"), {"code": "000000"})
        self.user.refresh_from_db()
        self.assertFalse(self.user.two_factor_enabled)

    def test_login_requires_second_factor(self):
        self.user.totp_secret = pyotp.random_base32()
        self.user.two_factor_enabled = True
        self.user.save()

        # Correct password alone does not log the user in.
        resp = self.client.post(
            reverse("login"), {"username": "tfa", "password": "pw"}
        )
        self.assertRedirects(resp, reverse("two_factor_verify"))
        self.assertNotIn("_auth_user_id", self.client.session)

        # Wrong code is rejected.
        self.client.post(reverse("two_factor_verify"), {"code": "000000"})
        self.assertNotIn("_auth_user_id", self.client.session)

        # Correct code completes the login.
        code = pyotp.TOTP(self.user.totp_secret).now()
        resp = self.client.post(reverse("two_factor_verify"), {"code": code})
        self.assertRedirects(resp, reverse("dashboard"))
        self.assertEqual(
            int(self.client.session["_auth_user_id"]), self.user.pk
        )

    def test_disable_2fa(self):
        self.user.totp_secret = pyotp.random_base32()
        self.user.two_factor_enabled = True
        self.user.save()
        self.client.login(username="tfa", password="pw")
        self.client.post(reverse("two_factor_disable"))
        self.user.refresh_from_db()
        self.assertFalse(self.user.two_factor_enabled)
        self.assertEqual(self.user.totp_secret, "")


class RecoveryCodeTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            "rc", email="rc@example.com", password="pw"
        )
        Account.objects.create(user=self.user)

    def test_generate_creates_hashed_codes(self):
        codes = self.user.generate_recovery_codes(count=8)
        self.assertEqual(len(codes), 8)
        self.assertEqual(self.user.recovery_codes.count(), 8)
        # Plaintext must never be stored.
        for code in codes:
            self.assertFalse(
                RecoveryCode.objects.filter(code_hash=code).exists()
            )
        self.assertEqual(self.user.unused_recovery_code_count, 8)

    def test_code_is_single_use(self):
        codes = self.user.generate_recovery_codes()
        code = codes[0]
        self.assertTrue(self.user.verify_recovery_code(code))
        # Same code can't be reused.
        self.assertFalse(self.user.verify_recovery_code(code))
        self.assertEqual(
            self.user.unused_recovery_code_count, len(codes) - 1
        )

    def test_code_normalization(self):
        codes = self.user.generate_recovery_codes()
        # Different formatting of the same code still verifies.
        messy = codes[0].replace("-", " ").upper()
        self.assertTrue(self.user.verify_recovery_code(messy))

    def test_wrong_code_rejected(self):
        self.user.generate_recovery_codes()
        self.assertFalse(self.user.verify_recovery_code("nope1-nope2"))

    def test_regenerate_invalidates_old_codes(self):
        old = self.user.generate_recovery_codes()
        self.user.generate_recovery_codes()  # new batch
        self.assertFalse(self.user.verify_recovery_code(old[0]))

    def test_enabling_2fa_generates_codes(self):
        self.client.login(username="rc", password="pw")
        self.client.get(reverse("security_settings"))
        secret = self.client.session["setup_totp_secret"]
        resp = self.client.post(
            reverse("two_factor_enable"), {"code": pyotp.TOTP(secret).now()}
        )
        self.assertEqual(resp.status_code, 200)  # shows codes page
        self.assertEqual(len(resp.context["codes"]), 10)
        self.assertEqual(self.user.recovery_codes.count(), 10)

    def test_login_with_recovery_code(self):
        self.user.totp_secret = pyotp.random_base32()
        self.user.two_factor_enabled = True
        self.user.save()
        codes = self.user.generate_recovery_codes()

        self.client.post(reverse("login"), {"username": "rc", "password": "pw"})
        resp = self.client.post(
            reverse("two_factor_verify"), {"recovery_code": codes[0]}
        )
        self.assertRedirects(resp, reverse("dashboard"))
        self.assertEqual(
            int(self.client.session["_auth_user_id"]), self.user.pk
        )
        self.assertEqual(self.user.unused_recovery_code_count, 9)
        # A security alert email is sent.
        self.assertTrue(
            any("recovery code" in m.subject.lower() for m in mail.outbox)
        )

    def test_disable_2fa_deletes_recovery_codes(self):
        self.user.totp_secret = pyotp.random_base32()
        self.user.two_factor_enabled = True
        self.user.save()
        self.user.generate_recovery_codes()
        self.client.login(username="rc", password="pw")
        self.client.post(reverse("two_factor_disable"))
        self.assertEqual(self.user.recovery_codes.count(), 0)


class ReportTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("rep", password="pw")
        self.acc = Account.objects.create(user=self.user, balance=Decimal("100.00"))
        Transaction.objects.create(
            receiver=self.acc, amount=Decimal("100.00"),
            transaction_type=Transaction.Type.DEPOSIT,
        )
        Transaction.objects.create(
            sender=self.acc, amount=Decimal("30.00"),
            transaction_type=Transaction.Type.WITHDRAW,
        )
        self.client.login(username="rep", password="pw")

    def test_report_page_summarises_flows(self):
        resp = self.client.get(reverse("reports"))
        self.assertEqual(resp.status_code, 200)
        summary = resp.context["summary"]
        self.assertEqual(summary["money_in"], Decimal("100.00"))
        self.assertEqual(summary["money_out"], Decimal("30.00"))
        self.assertEqual(summary["net"], Decimal("70.00"))

    def test_csv_export(self):
        resp = self.client.get(reverse("reports_csv"))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp["Content-Type"], "text/csv")
        body = resp.content.decode()
        self.assertIn("Date,Type,Direction,Counterparty,Amount,Status", body)
        self.assertIn("Deposit", body)

    def test_admin_report_access(self):
        admin = User.objects.create_user(
            "boss", password="pw", role=User.Role.ADMIN, is_staff=True
        )
        self.client.login(username="boss", password="pw")
        resp = self.client.get(reverse("admin_reports"))
        self.assertEqual(resp.status_code, 200)


class PasswordResetTests(TestCase):
    def test_reset_sends_email(self):
        User.objects.create_user("pr", email="pr@example.com", password="pw")
        resp = self.client.post(
            reverse("password_reset"), {"email": "pr@example.com"}
        )
        self.assertRedirects(resp, reverse("password_reset_done"))
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("reset", mail.outbox[0].subject.lower())


class RecoveryCodePdfTests(TestCase):
    def test_pdf_download(self):
        user = User.objects.create_user("pdf", password="pw")
        Account.objects.create(user=user)
        self.client.login(username="pdf", password="pw")
        resp = self.client.post(
            reverse("recovery_codes_pdf"),
            {"codes": ["abc12-def34", "56789-0abcd"]},
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp["Content-Type"], "application/pdf")
        self.assertIn("attachment", resp["Content-Disposition"])
        self.assertTrue(resp.content.startswith(b"%PDF"))

    def test_pdf_requires_post(self):
        user = User.objects.create_user("pdf2", password="pw")
        Account.objects.create(user=user)
        self.client.login(username="pdf2", password="pw")
        resp = self.client.get(reverse("recovery_codes_pdf"))
        self.assertRedirects(resp, reverse("security_settings"))


class CardTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            "carder", email="c@example.com", password="pw"
        )
        self.account = Account.objects.create(user=self.user)
        self.client.login(username="carder", password="pw")

    def test_issued_card_is_valid(self):
        card = Card.objects.create(account=self.account, card_type=Card.Type.DEBIT)
        self.assertEqual(len(card.card_number), 16)
        self.assertTrue(luhn_valid(card.card_number))
        self.assertEqual(len(card.cvv), 3)
        self.assertTrue(card.expiry_year > 0)
        self.assertTrue(card.masked_number.endswith(card.card_number[-4:]))

    def test_issue_card_via_view_sends_email(self):
        resp = self.client.post(reverse("cards"), {"card_type": "credit"})
        self.assertRedirects(resp, reverse("cards"))
        card = self.account.cards.get()
        self.assertEqual(card.card_type, Card.Type.CREDIT)
        self.assertTrue(any("card" in m.subject.lower() for m in mail.outbox))

    def test_invalid_card_type_rejected(self):
        self.client.post(reverse("cards"), {"card_type": "platinum"})
        self.assertEqual(self.account.cards.count(), 0)

    def test_freeze_and_unfreeze(self):
        card = Card.objects.create(account=self.account, card_type=Card.Type.DEBIT)
        self.client.post(reverse("card_toggle", args=[card.id]))
        card.refresh_from_db()
        self.assertEqual(card.status, Card.Status.FROZEN)
        self.client.post(reverse("card_toggle", args=[card.id]))
        card.refresh_from_db()
        self.assertEqual(card.status, Card.Status.ACTIVE)

    def test_cannot_toggle_another_users_card(self):
        other = User.objects.create_user("other2", password="pw")
        other_acc = Account.objects.create(user=other)
        card = Card.objects.create(account=other_acc, card_type=Card.Type.DEBIT)
        resp = self.client.post(reverse("card_toggle", args=[card.id]))
        self.assertEqual(resp.status_code, 404)
        card.refresh_from_db()
        self.assertEqual(card.status, Card.Status.ACTIVE)


class LoanTests(TestCase):
    def setUp(self):
        self.customer = User.objects.create_user(
            "borrower", email="b@example.com", password="pw"
        )
        self.account = Account.objects.create(user=self.customer)
        self.admin = User.objects.create_user(
            "loanboss", password="pw", role=User.Role.ADMIN, is_staff=True
        )

    def _apply(self, principal="1000.00", term=12):
        self.client.login(username="borrower", password="pw")
        return self.client.post(
            reverse("loans"),
            {"principal": principal, "term_months": term, "purpose": "Car"},
        )

    def test_application_creates_pending_loan(self):
        self._apply()
        loan = Loan.objects.get(borrower=self.customer)
        self.assertEqual(loan.status, Loan.Status.PENDING)
        self.assertEqual(loan.principal, Decimal("1000.00"))

    def test_pricing_uses_simple_interest(self):
        loan = Loan(principal=Decimal("1000.00"), term_months=12)
        loan.price(Decimal("12"))
        # 1000 + 1000 * 12% * 1yr = 1120
        self.assertEqual(loan.total_payable, Decimal("1120.00"))

    def test_approval_disburses_funds(self):
        self._apply()
        loan = Loan.objects.get(borrower=self.customer)
        self.client.login(username="loanboss", password="pw")
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(
                reverse("admin_loan_decide", args=[loan.id]),
                {"action": "approve", "annual_rate": "12"},
            )
        loan.refresh_from_db()
        self.account.refresh_from_db()
        self.assertEqual(loan.status, Loan.Status.ACTIVE)
        self.assertEqual(loan.total_payable, Decimal("1120.00"))
        self.assertEqual(self.account.balance, Decimal("1000.00"))
        self.assertTrue(
            Transaction.objects.filter(
                receiver=self.account, transaction_type=Transaction.Type.LOAN
            ).exists()
        )
        self.assertTrue(any("approved" in m.subject.lower() for m in mail.outbox))

    def test_rejection_does_not_disburse(self):
        self._apply()
        loan = Loan.objects.get(borrower=self.customer)
        self.client.login(username="loanboss", password="pw")
        self.client.post(
            reverse("admin_loan_decide", args=[loan.id]), {"action": "reject"}
        )
        loan.refresh_from_db()
        self.account.refresh_from_db()
        self.assertEqual(loan.status, Loan.Status.REJECTED)
        self.assertEqual(self.account.balance, Decimal("0.00"))

    def test_repayment_reduces_outstanding(self):
        loan = Loan.objects.create(
            borrower=self.customer,
            account=self.account,
            principal=Decimal("1000.00"),
            term_months=12,
            annual_rate=Decimal("12"),
            total_payable=Decimal("1120.00"),
            status=Loan.Status.ACTIVE,
        )
        self.account.balance = Decimal("500.00")
        self.account.save()
        self.client.login(username="borrower", password="pw")
        self.client.post(
            reverse("loan_detail", args=[loan.id]), {"amount": "200.00"}
        )
        loan.refresh_from_db()
        self.account.refresh_from_db()
        self.assertEqual(loan.amount_repaid, Decimal("200.00"))
        self.assertEqual(loan.outstanding, Decimal("920.00"))
        self.assertEqual(self.account.balance, Decimal("300.00"))

    def test_full_repayment_marks_paid_and_caps_amount(self):
        loan = Loan.objects.create(
            borrower=self.customer,
            account=self.account,
            principal=Decimal("1000.00"),
            term_months=12,
            annual_rate=Decimal("12"),
            total_payable=Decimal("1120.00"),
            status=Loan.Status.ACTIVE,
        )
        self.account.balance = Decimal("5000.00")
        self.account.save()
        self.client.login(username="borrower", password="pw")
        # Overpay — the view should only take what's owed (1120).
        self.client.post(
            reverse("loan_detail", args=[loan.id]), {"amount": "9999.00"}
        )
        loan.refresh_from_db()
        self.account.refresh_from_db()
        self.assertEqual(loan.status, Loan.Status.PAID)
        self.assertEqual(loan.amount_repaid, Decimal("1120.00"))
        self.assertEqual(self.account.balance, Decimal("3880.00"))

    def test_repayment_blocked_on_insufficient_balance(self):
        loan = Loan.objects.create(
            borrower=self.customer,
            account=self.account,
            principal=Decimal("1000.00"),
            term_months=12,
            total_payable=Decimal("1120.00"),
            status=Loan.Status.ACTIVE,
        )
        self.client.login(username="borrower", password="pw")
        self.client.post(
            reverse("loan_detail", args=[loan.id]), {"amount": "50.00"}
        )
        loan.refresh_from_db()
        self.assertEqual(loan.amount_repaid, Decimal("0.00"))

    def test_customer_cannot_decide_loans(self):
        self._apply()
        loan = Loan.objects.get(borrower=self.customer)
        # Still logged in as the borrower (a customer).
        resp = self.client.post(
            reverse("admin_loan_decide", args=[loan.id]),
            {"action": "approve", "annual_rate": "5"},
        )
        self.assertRedirects(resp, reverse("dashboard"))
        loan.refresh_from_db()
        self.assertEqual(loan.status, Loan.Status.PENDING)

    def test_cannot_view_another_users_loan(self):
        other = User.objects.create_user("other", password="pw")
        other_acc = Account.objects.create(user=other)
        loan = Loan.objects.create(
            borrower=other, account=other_acc,
            principal=Decimal("500.00"), term_months=6,
        )
        self.client.login(username="borrower", password="pw")
        resp = self.client.get(reverse("loan_detail", args=[loan.id]))
        self.assertEqual(resp.status_code, 404)


# Isolated cache so brute-force counters never leak into other test classes.
@override_settings(
    CACHES={
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": "ratelimit-tests",
        }
    },
    LOGIN_RATELIMIT_ATTEMPTS=3,
)
class RateLimitTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user("rl", password="pw")
        Account.objects.create(user=self.user)

    def tearDown(self):
        cache.clear()

    def test_login_locks_out_after_repeated_failures(self):
        # 3 bad passwords trip the limit.
        for _ in range(3):
            self.client.post(
                reverse("login"), {"username": "rl", "password": "wrong"}
            )
        # Now even the correct password is refused.
        resp = self.client.post(
            reverse("login"), {"username": "rl", "password": "pw"}, follow=True
        )
        self.assertNotIn("_auth_user_id", self.client.session)
        self.assertContains(resp, "Too many attempts")

    def test_successful_login_resets_counter(self):
        # Two failures, then a success clears the counter...
        for _ in range(2):
            self.client.post(
                reverse("login"), {"username": "rl", "password": "wrong"}
            )
        self.client.post(reverse("login"), {"username": "rl", "password": "pw"})
        self.assertIn("_auth_user_id", self.client.session)
        self.client.logout()
        # ...so a fresh run of failures starts from zero (not already locked).
        for _ in range(2):
            self.client.post(
                reverse("login"), {"username": "rl", "password": "wrong"}
            )
        resp = self.client.post(
            reverse("login"), {"username": "rl", "password": "pw"}
        )
        self.assertRedirects(resp, reverse("dashboard"))

    def test_2fa_attempts_are_limited(self):
        self.user.totp_secret = pyotp.random_base32()
        self.user.two_factor_enabled = True
        self.user.save()
        self.client.post(reverse("login"), {"username": "rl", "password": "pw"})
        for _ in range(3):
            self.client.post(reverse("two_factor_verify"), {"code": "000000"})
        # Even a correct code is now blocked.
        code = pyotp.TOTP(self.user.totp_secret).now()
        self.client.post(reverse("two_factor_verify"), {"code": code})
        self.assertNotIn("_auth_user_id", self.client.session)


class BeneficiaryTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("ben", password="pw")
        Account.objects.create(user=self.user)
        self.payee = User.objects.create_user("payee", password="pw")
        self.payee_acc = Account.objects.create(user=self.payee)
        self.client.login(username="ben", password="pw")

    def test_add_beneficiary(self):
        self.client.post(
            reverse("beneficiaries"),
            {"nickname": "Payee", "account_number": self.payee_acc.account_number},
        )
        self.assertEqual(self.user.beneficiaries.count(), 1)

    def test_invalid_account_rejected(self):
        self.client.post(
            reverse("beneficiaries"),
            {"nickname": "Ghost", "account_number": "000000000000"},
        )
        self.assertEqual(self.user.beneficiaries.count(), 0)

    def test_delete_beneficiary(self):
        b = Beneficiary.objects.create(
            owner=self.user, nickname="P", account_number=self.payee_acc.account_number
        )
        self.client.post(reverse("beneficiary_delete", args=[b.id]))
        self.assertEqual(self.user.beneficiaries.count(), 0)

    def test_cannot_delete_others_beneficiary(self):
        b = Beneficiary.objects.create(
            owner=self.payee, nickname="X", account_number="123456789012"
        )
        resp = self.client.post(reverse("beneficiary_delete", args=[b.id]))
        self.assertEqual(resp.status_code, 404)
        self.assertTrue(Beneficiary.objects.filter(pk=b.id).exists())


class ScheduledTransferTests(TestCase):
    def setUp(self):
        self.sender = User.objects.create_user("sch", password="pw")
        self.sender_acc = Account.objects.create(
            user=self.sender, balance=Decimal("1000.00")
        )
        self.recv = User.objects.create_user("rcv", password="pw")
        self.recv_acc = Account.objects.create(user=self.recv)

    def _schedule(self, freq, next_run):
        return ScheduledTransfer.objects.create(
            owner=self.sender,
            account=self.sender_acc,
            receiver_account_number=self.recv_acc.account_number,
            amount=Decimal("100.00"),
            frequency=freq,
            next_run=next_run,
        )

    def test_due_recurring_transfer_runs_and_advances(self):
        today = timezone.now().date()
        s = self._schedule(ScheduledTransfer.Frequency.WEEKLY, today)
        call_command("run_scheduled_transfers")
        s.refresh_from_db()
        self.sender_acc.refresh_from_db()
        self.recv_acc.refresh_from_db()
        self.assertEqual(self.sender_acc.balance, Decimal("900.00"))
        self.assertEqual(self.recv_acc.balance, Decimal("100.00"))
        self.assertEqual(s.next_run, today + timedelta(weeks=1))
        self.assertTrue(s.active)

    def test_once_transfer_deactivates(self):
        today = timezone.now().date()
        s = self._schedule(ScheduledTransfer.Frequency.ONCE, today)
        call_command("run_scheduled_transfers")
        s.refresh_from_db()
        self.assertFalse(s.active)

    def test_future_transfer_not_run(self):
        future = timezone.now().date() + timedelta(days=5)
        self._schedule(ScheduledTransfer.Frequency.DAILY, future)
        call_command("run_scheduled_transfers")
        self.sender_acc.refresh_from_db()
        self.assertEqual(self.sender_acc.balance, Decimal("1000.00"))

    def test_monthly_next_occurrence_handles_month_end(self):
        from datetime import date as _date

        s = self._schedule(ScheduledTransfer.Frequency.MONTHLY, _date(2026, 1, 31))
        # Jan 31 -> Feb 28 (2026 is not a leap year)
        self.assertEqual(s.next_occurrence(_date(2026, 1, 31)), _date(2026, 2, 28))


class BillPaymentTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("bill", password="pw")
        self.account = Account.objects.create(
            user=self.user, balance=Decimal("300.00")
        )
        self.client.login(username="bill", password="pw")

    def test_pay_bill_debits_and_records(self):
        self.client.post(
            reverse("bills"),
            {"biller": "electricity", "customer_reference": "M-123", "amount": "120.00"},
        )
        self.account.refresh_from_db()
        self.assertEqual(self.account.balance, Decimal("180.00"))
        self.assertEqual(self.account.bill_payments.count(), 1)
        self.assertTrue(
            Transaction.objects.filter(
                sender=self.account, transaction_type=Transaction.Type.BILL
            ).exists()
        )

    def test_insufficient_balance_blocks_payment(self):
        self.client.post(
            reverse("bills"),
            {"biller": "water", "customer_reference": "W-9", "amount": "999.00"},
        )
        self.account.refresh_from_db()
        self.assertEqual(self.account.balance, Decimal("300.00"))
        self.assertEqual(self.account.bill_payments.count(), 0)


class StatementPdfTests(TestCase):
    def test_statement_pdf_download(self):
        user = User.objects.create_user("stmt", password="pw")
        acc = Account.objects.create(user=user, balance=Decimal("500.00"))
        Transaction.objects.create(
            receiver=acc, amount=Decimal("500.00"),
            transaction_type=Transaction.Type.DEPOSIT,
        )
        self.client.login(username="stmt", password="pw")
        resp = self.client.get(reverse("statement_pdf") + "?period=all")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp["Content-Type"], "application/pdf")
        self.assertTrue(resp.content.startswith(b"%PDF"))
