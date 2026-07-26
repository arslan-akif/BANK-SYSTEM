"""Email notifications for account and transaction events.

Every helper is best-effort: if the mail backend fails we log and move on so a
notification problem can never roll back or block a banking operation. In
development the console email backend simply prints the message to the terminal.
"""

import logging

from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.template.loader import render_to_string
from django.utils.html import strip_tags

logger = logging.getLogger(__name__)


def _send(subject: str, template: str, context: dict, recipient: str) -> None:
    """Render ``template`` to HTML and email it to ``recipient``."""
    if not recipient:
        return
    try:
        html_body = render_to_string(template, context)
        text_body = strip_tags(html_body)
        message = EmailMultiAlternatives(
            subject=subject,
            body=text_body,
            from_email=settings.DEFAULT_FROM_EMAIL,
            to=[recipient],
        )
        message.attach_alternative(html_body, "text/html")
        message.send(fail_silently=False)
    except Exception:  # pragma: no cover - notification must never crash a request
        logger.exception("Failed to send email '%s' to %s", subject, recipient)


def send_welcome_email(user) -> None:
    _send(
        subject="Welcome to Zaiham Bank",
        template="emails/welcome.html",
        context={"user": user, "account": user.accounts.first()},
        recipient=user.email,
    )


def send_transaction_notification(account, transaction, direction: str) -> None:
    """Notify an account holder about a transaction.

    ``direction`` is "in" or "out" from this account's perspective and drives
    the wording in the template.
    """
    verb = {
        "deposit": "A deposit was made to",
        "withdraw": "A withdrawal was made from",
        "transfer_in": "You received a transfer in",
        "transfer_out": "You sent a transfer from",
    }.get(transaction.transaction_type if transaction.transaction_type != "transfer"
          else f"transfer_{'in' if direction == 'in' else 'out'}", "Activity on")

    _send(
        subject=f"Zaiham Bank — transaction alert (${transaction.amount:,.2f})",
        template="emails/transaction.html",
        context={
            "account": account,
            "transaction": transaction,
            "direction": direction,
            "verb": verb,
        },
        recipient=account.user.email,
    )


def send_2fa_status_email(user, enabled: bool) -> None:
    _send(
        subject="Zaiham Bank — two-factor authentication "
        + ("enabled" if enabled else "disabled"),
        template="emails/two_factor.html",
        context={"user": user, "enabled": enabled},
        recipient=user.email,
    )


def send_recovery_code_used_email(user, remaining: int) -> None:
    _send(
        subject="Zaiham Bank — a backup recovery code was used",
        template="emails/recovery_used.html",
        context={"user": user, "remaining": remaining},
        recipient=user.email,
    )


def send_loan_decision_email(loan) -> None:
    approved = loan.status == loan.Status.ACTIVE
    _send(
        subject="Zaiham Bank — your loan application was "
        + ("approved" if approved else "declined"),
        template="emails/loan_decision.html",
        context={"loan": loan, "approved": approved},
        recipient=loan.borrower.email,
    )


def send_loan_repayment_email(loan, amount, paid_off: bool) -> None:
    _send(
        subject="Zaiham Bank — loan "
        + ("paid off" if paid_off else "repayment received"),
        template="emails/loan_repayment.html",
        context={"loan": loan, "amount": amount, "paid_off": paid_off},
        recipient=loan.borrower.email,
    )


def send_card_issued_email(card) -> None:
    _send(
        subject=f"Zaiham Bank — your new {card.get_card_type_display().lower()} card",
        template="emails/card_issued.html",
        context={"card": card},
        recipient=card.account.user.email,
    )
