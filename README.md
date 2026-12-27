# Adder

Owner-only Telegram control bot for connecting and monitoring multiple Telegram user accounts.

## Features
- QR-based account login through a private control-bot chat.
- Encrypted Telethon session storage (Fernet).
- Owner-only account listing, configured-group listing, status, monitoring toggle and logout.
- Strict `TARGET_GROUPS` allowlist: events from every other group are ignored.
- Group membership/admin-change event logging and owner notifications.
- Automatic reconnect attempts for saved sessions.

**Safety boundary:** Adder observes and reports membership/admin changes. It does not re-add removed accounts, reverse kicks/bans, or restore admin permissions against a group's owner's decision.

## Setup
1. Create a Telegram bot with BotFather.
2. Obtain Telegram API ID and API hash from Telegram's developer portal.
3. Install Python 3.11+ and dependencies: `pip install -r requirements.txt`.
4. Copy `.env.example` to `.env`, fill in the credentials, and replace the sample `TARGET_GROUPS` values with the full numeric IDs of the groups you want monitored. Separate multiple IDs with commas. An empty `TARGET_GROUPS` value monitors no groups.
5. Generate a Fernet key:
   ```bash
   python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
   ```
6. Run: `python main.py`.

Keep `.env`, the database, and backups private. Never commit account sessions, API hashes, bot tokens, or the encryption key.

## Bot commands
- `/start` — dashboard
- `/login` — show a QR code to connect an account
- `/accounts` — connected accounts
- `/groups` — show only the configured `TARGET_GROUPS` IDs and any names resolved by connected accounts
- `/count` — connected account count
- `/status` — runtime status
- `/on` and `/off` — enable/disable monitoring
- `/logout ACCOUNT_ID` — disconnect and revoke a saved account session

The QR login flow does not collect Telegram two-step verification passwords. Accounts that require a 2FA password are not added by this flow.
