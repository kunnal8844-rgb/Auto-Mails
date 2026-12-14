# HUNTER — Rise Again

HUNTER is a local web app for composing and sending individual, personalized emails through Gmail SMTP. Direct email sending does not require AI, Ollama, a CSV file, or draft generation.

## Features

- Dark, responsive HUNTER interface with sender-specific Subject and Body templates.
- Enter recipient addresses in the UI, one per line. Blank lines and duplicate addresses are ignored. Use `Name, email@example.com` for an explicit name.
- `{first_name}` and `{name}` placeholders are personalized from the supplied name or email username.
- Test Mode sends immediately to the listed recipients with `[TEST]` added to each Subject. It sends real email, so use inboxes you control.
- Live Mode sends one email per recipient using Gmail SMTP with STARTTLS and a selectable 60–80, 60–100, or 60–120 second delay.
- Configure and rotate up to five sender accounts. The app tracks sent counts in SQLite but does not impose daily or batch caps; Gmail's own limits still apply.
- App Passwords are stored by the backend and are not returned in API responses. Keep the local project directory private.
- The tracker supports selecting and deleting records, or saving selected records to a password-protected local archive.
- Sent-today totals include successful Test and Live sends recorded for the current local date.

## Windows PowerShell Setup

From `D:\Int PR`:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
uvicorn backend.app:app --reload
```

Open **http://127.0.0.1:8000**.

## Start with One Sender

1. Select **Sender 1**, enable it, and enter the sender display name and Gmail address.
2. Create a 16-character Google App Password after enabling 2-Step Verification. Enter it in the password field.
3. Enter a Subject and Body. For example:

   ```text
   Subject: Hello {first_name}
   Body: Hi {first_name},

   I wanted to introduce myself...

   Best,
   Your Name
   ```

4. Click **Save Sender Pool**.
5. In Test Mode, paste a few email addresses you own, one per line. For explicit names, use `Alex Example, alex@example.com`.
6. Click **Send Test Emails (Instant)**. HUNTER sends one immediate email per unique valid address and prefixes the Subject with `[TEST]`.

Test Mode is not a dry run: it delivers email to the addresses in the recipient box. Only proceed to Live Mode when the copy and recipient list are correct.

## Data

Runtime data is stored locally under `data/` and excluded from Git, including sender credentials, recipient lists, SQLite logs, drafts, resume details, uploaded files, and the archive. Configure `ARCHIVE_DEFAULT_PASSWORD` in `.env` before first use; the password verifier is stored as a salted hash in `data/outreach_archive_auth.json`.
Configure `ARCHIVE_ALERT_EMAIL` to receive a notification after four consecutive failed archive unlock attempts. Alerts are sent through the configured `GMAIL_USER` and `GMAIL_APP_PASSWORD` SMTP credentials.

Never commit `.env` or local files from `data/`. The `.gitignore` keeps those files and local editor/virtual-environment settings out of a future GitHub push. `.env.example` contains placeholders only and can be tracked as a configuration template.
