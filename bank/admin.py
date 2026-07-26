"""Django admin registrations for the bank models.

This is the built-in ``/admin/`` site — separate from the custom admin panel
under ``/manage/``. It's handy for superusers doing low-level data edits.
"""

from django.contrib import admin
from django.contrib.auth.admin import UserAdmin as BaseUserAdmin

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
)


@admin.register(User)
class UserAdmin(BaseUserAdmin):
    list_display = (
        "username",
        "email",
        "first_name",
        "role",
        "two_factor_enabled",
        "is_staff",
    )
    list_filter = ("role", "two_factor_enabled", "is_staff", "is_superuser", "is_active")
    # Add our custom fields to the default fieldsets.
    fieldsets = BaseUserAdmin.fieldsets + (
        ("Bank", {"fields": ("role", "two_factor_enabled")}),
    )


@admin.register(Loan)
class LoanAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "borrower",
        "principal",
        "annual_rate",
        "term_months",
        "status",
        "amount_repaid",
        "created_at",
    )
    list_filter = ("status",)
    search_fields = ("borrower__username", "borrower__email", "account__account_number")
    readonly_fields = ("created_at", "decided_at", "total_payable", "amount_repaid")


@admin.register(Card)
class CardAdmin(admin.ModelAdmin):
    list_display = ("masked_number", "card_type", "account", "status", "expiry_display", "created_at")
    list_filter = ("card_type", "status")
    search_fields = ("card_number", "account__account_number", "account__user__username")
    readonly_fields = ("card_number", "cvv", "expiry_month", "expiry_year", "created_at")


@admin.register(RecoveryCode)
class RecoveryCodeAdmin(admin.ModelAdmin):
    list_display = ("user", "is_used", "used_at", "created_at")
    list_filter = ("used_at",)
    search_fields = ("user__username", "user__email")
    readonly_fields = ("code_hash", "created_at", "used_at")


@admin.register(Account)
class AccountAdmin(admin.ModelAdmin):
    list_display = ("account_number", "user", "balance", "status", "created_at")
    list_filter = ("status",)
    search_fields = ("account_number", "user__username", "user__email")
    readonly_fields = ("account_number", "created_at")


@admin.register(Beneficiary)
class BeneficiaryAdmin(admin.ModelAdmin):
    list_display = ("nickname", "owner", "account_number", "created_at")
    search_fields = ("nickname", "owner__username", "account_number")


@admin.register(ScheduledTransfer)
class ScheduledTransferAdmin(admin.ModelAdmin):
    list_display = (
        "owner",
        "receiver_account_number",
        "amount",
        "frequency",
        "next_run",
        "active",
    )
    list_filter = ("frequency", "active")
    search_fields = ("owner__username", "receiver_account_number")


@admin.register(BillPayment)
class BillPaymentAdmin(admin.ModelAdmin):
    list_display = ("biller", "account", "customer_reference", "amount", "created_at")
    list_filter = ("biller",)
    search_fields = ("account__account_number", "customer_reference")


@admin.register(Transaction)
class TransactionAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "transaction_type",
        "amount",
        "sender",
        "receiver",
        "status",
        "created_at",
    )
    list_filter = ("transaction_type", "status")
    search_fields = ("sender__account_number", "receiver__account_number")
    readonly_fields = ("created_at",)
