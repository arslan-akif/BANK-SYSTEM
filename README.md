# Zaiham Bank Management System

A simple digital banking system built with **Django** and **SQLite**, implementing
the [Product Requirements Document](Product%20Requirements%20Document%20-%20Zaiham%20Bank%20Management%20System.pdf).
Customers can open an account, deposit, withdraw, transfer money and review their
transaction history. Admins get a back-office panel to manage users, accounts and
transactions.

## Features

**Customer**
- Register & login (secure, hashed passwords via Django auth)
- **Two-factor authentication (2FA)** with any TOTP authenticator app,
  plus single-use **backup recovery codes** for lost devices
- **Password reset** by email
- Dashboard with balance, account info & recent activity
- Deposit, withdraw and transfer money
- **Beneficiaries** — save trusted payees for one-tap transfers
- **Scheduled & recurring transfers** — future-dated / daily / weekly / monthly, run automatically
- **Bill payments** — pay billers (electricity, internet, …) from your account
- **Loans** — apply for a loan, track repayment progress, and repay from your account
- **Debit & credit cards** — issue Luhn-valid cards, reveal details, freeze/unfreeze
- **Email notifications** on welcome, deposit, withdrawal, transfers, loans and cards
- Full transaction history
- **Financial reports** with time filters, a visual breakdown, CSV export and **PDF statements**

**Admin**
- Separate admin panel (`/manage/`) with system stats
- View all users, accounts and transactions
- **Loan management** — review applications, approve (set the rate & disburse) or reject
- **Card overview** — see every issued card across all accounts
- **System reports** — total on deposit, volume by type, top accounts, loans outstanding
- Freeze / activate any account
- Plus Django's built-in admin at `/admin/`

**Under the hood**
- Money operations run inside atomic DB transactions with row-level locking
  (`select_for_update`) so concurrent requests can't corrupt a balance
- Balance checks prevent overdrafts; transfers validate the recipient, block
  self-transfers and reject frozen accounts
- **Brute-force protection**: repeated failed login / 2FA attempts from an IP are
  rate-limited (cache-backed, configurable) and temporarily locked out
- Email notifications fire on `transaction.on_commit`, so they're only sent
  when the operation truly succeeds, and never block a request if mail fails
- 2FA uses TOTP (`pyotp`); the setup QR code is rendered as inline SVG with no
  image-library dependency
- Backup recovery codes are stored **hashed** (never plaintext), shown once at
  generation, single-use, and usable at login instead of a TOTP code. They can
  be downloaded as **.txt** or **PDF** (generated in-memory, never stored)
- Loans are priced with simple interest and disbursed atomically; repayments
  lock the account row and never take more than what's owed
- Card numbers are Luhn-valid synthetic values, masked by default with a reveal
  toggle (note: a real system would tokenise the PAN and never store the CVV)
- Transfer logic lives in one shared `services.transfer_funds` helper, reused by
  the transfer view and the scheduled-transfer command (no duplicated money code)
- Scheduled transfers are executed by the `run_scheduled_transfers` management
  command — point cron / Task Scheduler / Celery beat at it
- 63 automated tests covering money flows, access control, email, 2FA, recovery
  codes, rate limiting, loans, cards, beneficiaries, scheduled transfers, bill
  payments, statements and reports

## Tech stack

| Layer     | Choice                                  |
|-----------|-----------------------------------------|
| Language  | Python 3.10+                            |
| Framework | Django 4.2                              |
| Database  | SQLite                                  |
| Frontend  | Django Templates + Bootstrap 5          |
| Security  | Django auth, password hashing, CSRF, 2FA (TOTP), rate limiting |
| 2FA       | `pyotp` + `qrcode`                      |
| Email     | Django email (console backend in dev)   |
| PDF       | `reportlab` (recovery-code export)      |


<img width="1154" height="516" alt="Screenshot_27-7-2026_2022_127 0 0 1" src="https://github.com/user-attachments/assets/268142b3-c33c-46dd-b523-a53fcd277106" />

<img width="1154" height="509" alt="Screenshot_27-7-2026_2411_127 0 0 1" src="https://github.com/user-attachments/assets/70834861-2b68-4a9a-8028-c1f62ec432eb" />


## Getting started

From the project root:

```bash
# 1. Create & activate a virtual environment
python -m venv venv
venv\Scripts\activate        # Windows
# source venv/bin/activate   # macOS / Linux

# 2. Install dependencies
pip install -r requirements.txt

# 3. Apply database migrations
python manage.py migrate

# 4. (Optional) Load demo data — admin + two customers with sample transactions
python manage.py seed_demo

# 5. Run the development server
python manage.py runserver
```

Then open http://127.0.0.1:8000/

### Demo logins (after `seed_demo`)

| Role     | Username | Password    |
|----------|----------|-------------|
| Admin    | `admin`  | `admin12345`|
| Customer | `alice`  | `demo12345` |
| Customer | `bob`    | `demo12345` |

> To create your own admin instead: `python manage.py createsuperuser`

### Scheduled transfers

Recurring/future-dated transfers are executed by a management command. Run it on
a timer (cron, Windows Task Scheduler, Celery beat, …); each run processes every
transfer whose next date has arrived:

```bash
python manage.py run_scheduled_transfers
```

## Running the tests

```bash
python manage.py test bank
```

## Project structure

```
config/            Django project settings & root URLs
bank/              The banking app
  models.py        User, Account, Transaction, RecoveryCode, Loan, Card,
                   Beneficiary, ScheduledTransfer, BillPayment
  views.py         Auth+2FA, dashboard, money ops, payments, reports, admin
  forms.py         Registration & money-movement forms with validation
  services.py      Shared atomic transfer helper (view + scheduler)
  notifications.py Email notification helpers
  ratelimit.py     Cache-backed brute-force rate limiter
  utils.py         Inline-SVG QR code generator (for 2FA setup)
  urls.py          App routes
  admin.py         Django admin registrations
  tests.py         Test suite
  management/commands/seed_demo.py               Demo data loader
  management/commands/run_scheduled_transfers.py Scheduled-transfer runner
templates/         HTML templates (Bootstrap 5)
  emails/          HTML email templates
static/css/        Custom Zaiham theme
```

## Key routes

| URL                         | Who       | Purpose                        |
|-----------------------------|-----------|--------------------------------|
| `/register/`                | Public    | Open an account                |
| `/login/` · `/logout/`      | Public    | Authentication (with 2FA step) |
| `/login/verify/`            | Public    | 2FA code entry                 |
| `/password-reset/`          | Public    | Email-based password reset     |
| `/`                         | Customer  | Dashboard                      |
| `/deposit/` `/withdraw/` `/transfer/` | Customer | Money operations     |
| `/beneficiaries/`           | Customer  | Saved payees                   |
| `/scheduled/`               | Customer  | Scheduled / recurring transfers |
| `/bills/`                   | Customer  | Pay billers                    |
| `/history/`                 | Customer  | Transaction history            |
| `/loans/` · `/loans/<id>/`  | Customer  | Apply for / view / repay loans |
| `/cards/`                   | Customer  | Issue, reveal, freeze/unfreeze cards |
| `/reports/` · `/reports/export/` · `/statement/` | Customer | Report, CSV & PDF statement |
| `/security/`                | Customer  | Enable / disable 2FA, manage codes |
| `/security/2fa/recovery-codes/` | Customer | Regenerate backup codes    |
| `/security/2fa/recovery-codes/pdf/` | Customer | Download codes as PDF  |
| `/account/`                 | Customer  | Account details                |
| `/manage/`                  | Admin     | Admin dashboard                |
| `/manage/users/` `/accounts/` `/transactions/` `/reports/` | Admin | Management + reports |
| `/manage/loans/` `/manage/cards/` | Admin | Loan decisions & card overview |
| `/admin/`                   | Superuser | Django's built-in admin        |

## Email & 2FA

**Email** — In development, emails are printed to the console (the terminal
running `runserver`), so no SMTP setup is needed to see welcome messages,
transaction alerts and password-reset links. To send real email, set these
environment variables and Django will use SMTP:

```bash
EMAIL_BACKEND=django.core.mail.backends.smtp.EmailBackend
EMAIL_HOST=smtp.example.com
EMAIL_PORT=587
EMAIL_USE_TLS=true
EMAIL_HOST_USER=you@example.com
EMAIL_HOST_PASSWORD=your-app-password
DEFAULT_FROM_EMAIL="Zaiham Bank <no-reply@zaiham.bank>"
```

**2FA** — A customer enables it from **Security** in the navbar: scan the QR code
with an authenticator app (Google Authenticator, Authy, 1Password, …) and confirm
a 6-digit code. After that, every login asks for a code before completing.

**Backup recovery codes** — Enabling 2FA hands the user a one-time set of 10
backup codes (shown once, downloadable as **.txt** or **PDF**). If they lose their
authenticator, they can enter a backup code instead of a TOTP code at login —
each works exactly once. The Security page shows how many remain, warns when
running low, and can regenerate a fresh set (which invalidates the old ones).
Only salted hashes are stored, and using a code triggers a security-alert email.

**Rate limiting** — Repeated failed login and 2FA attempts from the same IP are
throttled. After `LOGIN_RATELIMIT_ATTEMPTS` failures (default 5) within
`LOGIN_RATELIMIT_WINDOW` seconds (default 900), further attempts are blocked
until the window elapses; a successful login clears the counter. It's backed by
Django's cache — the in-memory cache is fine for the dev server, but in
production point `CACHES` at a shared backend (Redis/Memcached) so the limit
holds across worker processes.

## Notes & scope

This is an MVP per the PRD, now extended with email notifications, 2FA, reports
and password reset. Still out of scope: loans, cards, mobile app, online
payments and investments.

The included `SECRET_KEY` and `DEBUG = True` are for local development only.
For production, move the secret to an environment variable, set `DEBUG = False`
and configure `ALLOWED_HOSTS`. Note that Django's built-in `/admin/` login is
separate and does not enforce the app's 2FA — keep it restricted to trusted
superusers.
