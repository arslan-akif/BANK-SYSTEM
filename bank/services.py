"""Reusable money-movement helpers shared by views and background jobs.

Keeping the transfer logic here (rather than in a view) lets the scheduled
transfer command reuse exactly the same atomic, race-safe path.
"""

from decimal import Decimal

from django.db import transaction as db_transaction

from .models import Account, Transaction
from .notifications import send_transaction_notification


def transfer_funds(sender_account, receiver_account_number, amount, description=None):
    """Move ``amount`` from ``sender_account`` to another account by number.

    Returns ``(transaction, error)``. On failure ``transaction`` is ``None`` and
    ``error`` is a human-readable message. Runs atomically with both account
    rows locked so balances can't be raced, and emails both parties on commit.
    """
    amount = Decimal(amount)
    if receiver_account_number == sender_account.account_number:
        return None, "You can't transfer to your own account."

    with db_transaction.atomic():
        sender = Account.objects.select_for_update().get(pk=sender_account.pk)
        try:
            receiver = Account.objects.select_for_update().get(
                account_number=receiver_account_number
            )
        except Account.DoesNotExist:
            return None, "Recipient account not found."

        if not sender.is_active:
            return None, "Your account is not active."
        if not receiver.is_active:
            return None, "The recipient's account is not active."
        if amount > sender.balance:
            return None, "Insufficient balance."

        sender.balance -= amount
        receiver.balance += amount
        sender.save(update_fields=["balance"])
        receiver.save(update_fields=["balance"])
        tx = Transaction.objects.create(
            sender=sender,
            receiver=receiver,
            amount=amount,
            transaction_type=Transaction.Type.TRANSFER,
            description=description or f"Transfer to {receiver.account_number}",
        )
        db_transaction.on_commit(
            lambda: send_transaction_notification(sender, tx, "out")
        )
        db_transaction.on_commit(
            lambda: send_transaction_notification(receiver, tx, "in")
        )
        return tx, None
