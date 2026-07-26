"""Forms for registration and money movement.

All money inputs are validated here: amounts must be positive and are capped
so a typo can't create an absurd transaction. Account-level checks that need
the current user (e.g. "do you have enough balance?") live in the views.
"""

from decimal import Decimal

from django import forms
from django.conf import settings
from django.contrib.auth.forms import UserCreationForm
from django.utils import timezone

from .models import Account, BillPayment, ScheduledTransfer, User


def _validate_account_number(number):
    """Shared validation: a real 12-digit account number in the bank."""
    number = number.strip()
    if not number.isdigit() or len(number) != 12:
        raise forms.ValidationError("Enter a valid 12-digit account number.")
    if not Account.objects.filter(account_number=number).exists():
        raise forms.ValidationError("No account found with that number.")
    return number

# A single place to tune limits, shared by every money form.
MIN_AMOUNT = Decimal("0.01")
MAX_AMOUNT = Decimal("1000000.00")


class RegistrationForm(UserCreationForm):
    """Sign-up form. Email is required and must be unique."""

    first_name = forms.CharField(max_length=150, required=True, label="Full name")
    email = forms.EmailField(required=True)

    class Meta:
        model = User
        fields = ("username", "first_name", "email", "password1", "password2")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            field.widget.attrs.setdefault("class", "form-control")

    def clean_email(self):
        email = self.cleaned_data["email"].strip().lower()
        if User.objects.filter(email__iexact=email).exists():
            raise forms.ValidationError("An account with this email already exists.")
        return email


class AmountForm(forms.Form):
    """Base form for a single positive money amount (deposit / withdraw)."""

    amount = forms.DecimalField(
        max_digits=14,
        decimal_places=2,
        min_value=MIN_AMOUNT,
        max_value=MAX_AMOUNT,
        widget=forms.NumberInput(
            attrs={"class": "form-control", "step": "0.01", "placeholder": "0.00"}
        ),
    )

    def clean_amount(self):
        amount = self.cleaned_data["amount"]
        if amount <= 0:
            raise forms.ValidationError("Amount must be greater than zero.")
        return amount


class DepositForm(AmountForm):
    pass


class WithdrawForm(AmountForm):
    pass


class TransferForm(AmountForm):
    """Transfer to another account by its account number."""

    receiver_account_number = forms.CharField(
        max_length=12,
        label="Recipient account number",
        widget=forms.TextInput(
            attrs={"class": "form-control", "placeholder": "12-digit account number"}
        ),
    )

    # Keep field order friendly: recipient first, then amount.
    field_order = ["receiver_account_number", "amount"]

    def clean_receiver_account_number(self):
        number = self.cleaned_data["receiver_account_number"].strip()
        if not number.isdigit() or len(number) != 12:
            raise forms.ValidationError("Enter a valid 12-digit account number.")
        if not Account.objects.filter(account_number=number).exists():
            raise forms.ValidationError("No account found with that number.")
        return number


class LoanApplicationForm(forms.Form):
    """Apply for a loan: amount, term and an optional purpose."""

    principal = forms.DecimalField(
        label="Loan amount",
        max_digits=14,
        decimal_places=2,
        min_value=Decimal("100.00"),
        widget=forms.NumberInput(
            attrs={"class": "form-control", "step": "0.01", "placeholder": "0.00"}
        ),
    )
    term_months = forms.IntegerField(
        label="Term (months)",
        min_value=1,
        widget=forms.NumberInput(attrs={"class": "form-control", "placeholder": "12"}),
    )
    purpose = forms.CharField(
        required=False,
        max_length=255,
        widget=forms.TextInput(
            attrs={"class": "form-control", "placeholder": "e.g. Car purchase"}
        ),
    )

    def clean_principal(self):
        principal = self.cleaned_data["principal"]
        if principal > Decimal(str(settings.MAX_LOAN_AMOUNT)):
            raise forms.ValidationError(
                f"The maximum loan amount is ${settings.MAX_LOAN_AMOUNT:,.0f}."
            )
        return principal

    def clean_term_months(self):
        term = self.cleaned_data["term_months"]
        if term > settings.MAX_LOAN_TERM_MONTHS:
            raise forms.ValidationError(
                f"The maximum term is {settings.MAX_LOAN_TERM_MONTHS} months."
            )
        return term


class RepaymentForm(AmountForm):
    """Repay part (or all) of a loan from the linked account."""

    pass


class LoanDecisionForm(forms.Form):
    """Admin approval: set the interest rate to apply."""

    annual_rate = forms.DecimalField(
        label="Annual interest rate (%)",
        max_digits=5,
        decimal_places=2,
        min_value=Decimal("0.00"),
        max_value=Decimal("100.00"),
        widget=forms.NumberInput(attrs={"class": "form-control", "step": "0.01"}),
    )


class BeneficiaryForm(forms.Form):
    """Save a trusted payee for quick transfers."""

    nickname = forms.CharField(
        max_length=50,
        widget=forms.TextInput(
            attrs={"class": "form-control", "placeholder": "e.g. Mom"}
        ),
    )
    account_number = forms.CharField(
        max_length=12,
        widget=forms.TextInput(
            attrs={"class": "form-control", "placeholder": "12-digit account number"}
        ),
    )

    def clean_account_number(self):
        return _validate_account_number(self.cleaned_data["account_number"])


class ScheduledTransferForm(forms.Form):
    """Set up a future-dated or recurring transfer."""

    receiver_account_number = forms.CharField(
        max_length=12,
        label="Recipient account number",
        widget=forms.TextInput(attrs={"class": "form-control", "placeholder": "12-digit account number"}),
    )
    amount = forms.DecimalField(
        max_digits=14,
        decimal_places=2,
        min_value=MIN_AMOUNT,
        max_value=MAX_AMOUNT,
        widget=forms.NumberInput(attrs={"class": "form-control", "step": "0.01", "placeholder": "0.00"}),
    )
    frequency = forms.ChoiceField(
        choices=ScheduledTransfer.Frequency.choices,
        widget=forms.Select(attrs={"class": "form-select"}),
    )
    start_date = forms.DateField(
        label="First run",
        widget=forms.DateInput(attrs={"class": "form-control", "type": "date"}),
    )

    def clean_receiver_account_number(self):
        return _validate_account_number(self.cleaned_data["receiver_account_number"])

    def clean_start_date(self):
        start = self.cleaned_data["start_date"]
        if start < timezone.now().date():
            raise forms.ValidationError("The first run can't be in the past.")
        return start


class BillPaymentForm(forms.Form):
    """Pay a biller from the customer's account."""

    biller = forms.ChoiceField(
        choices=BillPayment.BILLERS,
        widget=forms.Select(attrs={"class": "form-select"}),
    )
    customer_reference = forms.CharField(
        max_length=50,
        label="Your reference / account with biller",
        widget=forms.TextInput(attrs={"class": "form-control", "placeholder": "e.g. meter or account no."}),
    )
    amount = forms.DecimalField(
        max_digits=14,
        decimal_places=2,
        min_value=MIN_AMOUNT,
        max_value=MAX_AMOUNT,
        widget=forms.NumberInput(attrs={"class": "form-control", "step": "0.01", "placeholder": "0.00"}),
    )
