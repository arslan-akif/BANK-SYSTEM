"""Seed the database with a demo admin, demo customers and sample activity.

Idempotent: running it twice won't create duplicates. Handy for local demos.

    python manage.py seed_demo
"""

from datetime import timedelta
from decimal import Decimal

from django.core.management.base import BaseCommand
from django.db import transaction
from django.utils import timezone

from bank.models import (
    Account,
    Beneficiary,
    BillPayment,
    Card,
    Loan,
    ScheduledTransfer,
    Transaction,
    User,
)


class Command(BaseCommand):
    help = "Create demo admin/customer accounts with sample transactions."

    @transaction.atomic
    def handle(self, *args, **options):
        # --- Admin ---
        admin, created = User.objects.get_or_create(
            username="admin",
            defaults={
                "email": "admin@zaiham.bank",
                "first_name": "Bank Admin",
                "role": User.Role.ADMIN,
                "is_staff": True,
                "is_superuser": True,
            },
        )
        if created:
            admin.set_password("admin12345")
            admin.save()
            self.stdout.write(self.style.SUCCESS("Created admin (admin / admin12345)"))

        # --- Demo customers ---
        alice = self._make_customer("alice", "Alice Karim", "alice@example.com")
        bob = self._make_customer("bob", "Bob Hassan", "bob@example.com")

        alice_acc = alice.accounts.first()
        bob_acc = bob.accounts.first()

        # Seed a little money and history only on a fresh account.
        if alice_acc.balance == 0 and not alice_acc.received_transactions.exists():
            self._deposit(alice_acc, Decimal("1500.00"))
            self._deposit(bob_acc, Decimal("400.00"))
            self._withdraw(alice_acc, Decimal("200.00"))
            self._transfer(alice_acc, bob_acc, Decimal("350.00"))
            self.stdout.write(self.style.SUCCESS("Seeded sample transactions."))

        # A sample active loan and cards for Alice.
        if not alice.loans.exists():
            loan = Loan(
                borrower=alice,
                account=alice_acc,
                principal=Decimal("5000.00"),
                term_months=24,
                purpose="Home renovation",
                status=Loan.Status.ACTIVE,
                decided_at=timezone.now(),
                decided_by=admin,
            )
            loan.price(Decimal("12"))
            loan.save()
            self.stdout.write(self.style.SUCCESS("Seeded a sample loan for alice."))

        # A pending application for Bob so the admin panel has something to act on.
        if not bob.loans.exists():
            Loan.objects.create(
                borrower=bob,
                account=bob_acc,
                principal=Decimal("2000.00"),
                term_months=12,
                purpose="New laptop",
            )

        if not alice_acc.cards.exists():
            Card.objects.create(account=alice_acc, card_type=Card.Type.DEBIT)
            Card.objects.create(account=alice_acc, card_type=Card.Type.CREDIT)
            self.stdout.write(self.style.SUCCESS("Seeded sample cards for alice."))

        # A saved beneficiary, a recurring transfer and a bill payment for Alice.
        Beneficiary.objects.get_or_create(
            owner=alice,
            account_number=bob_acc.account_number,
            defaults={"nickname": "Bob"},
        )
        if not alice.scheduled_transfers.exists():
            ScheduledTransfer.objects.create(
                owner=alice,
                account=alice_acc,
                receiver_account_number=bob_acc.account_number,
                amount=Decimal("50.00"),
                frequency=ScheduledTransfer.Frequency.MONTHLY,
                next_run=timezone.now().date() + timedelta(days=7),
            )
        if not alice_acc.bill_payments.exists() and alice_acc.balance >= Decimal("60"):
            self._pay_bill(alice_acc, "internet", "INT-4471", Decimal("60.00"))
            self.stdout.write(self.style.SUCCESS("Seeded beneficiary, schedule & bill."))

        self.stdout.write(self.style.SUCCESS("Done. Demo customer login: alice / demo12345"))

    def _pay_bill(self, account, biller, reference, amount):
        account.balance -= amount
        account.save(update_fields=["balance"])
        BillPayment.objects.create(
            account=account, biller=biller, customer_reference=reference, amount=amount
        )
        Transaction.objects.create(
            sender=account,
            amount=amount,
            transaction_type=Transaction.Type.BILL,
            description=f"Bill payment: {biller.title()}",
        )

    def _make_customer(self, username, full_name, email):
        user, created = User.objects.get_or_create(
            username=username,
            defaults={
                "email": email,
                "first_name": full_name,
                "role": User.Role.CUSTOMER,
            },
        )
        if created:
            user.set_password("demo12345")
            user.save()
        if not user.accounts.exists():
            Account.objects.create(user=user)
        return user

    def _deposit(self, account, amount):
        account.balance += amount
        account.save(update_fields=["balance"])
        Transaction.objects.create(
            receiver=account,
            amount=amount,
            transaction_type=Transaction.Type.DEPOSIT,
            description="Initial deposit",
        )

    def _withdraw(self, account, amount):
        account.balance -= amount
        account.save(update_fields=["balance"])
        Transaction.objects.create(
            sender=account,
            amount=amount,
            transaction_type=Transaction.Type.WITHDRAW,
            description="ATM withdrawal",
        )

    def _transfer(self, sender, receiver, amount):
        sender.balance -= amount
        receiver.balance += amount
        sender.save(update_fields=["balance"])
        receiver.save(update_fields=["balance"])
        Transaction.objects.create(
            sender=sender,
            receiver=receiver,
            amount=amount,
            transaction_type=Transaction.Type.TRANSFER,
            description=f"Transfer to {receiver.account_number}",
        )
