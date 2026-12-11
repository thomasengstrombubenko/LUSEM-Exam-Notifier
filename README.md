# LUSEM Exam Notifier

A small scheduled Python script that reads exam events from an iCalendar (ICS)
feed and starts Listmonk email campaigns with reminders about exam registration.
The messages are sent on the calculated registration opening date, one week
before registration closes, and on the registration closing date. Dates use the
configured timezone (Europe/Stockholm by default).

## Use and contributions

You are welcome to fork this repository and run your own instance of the
notifier. Configure it with your own calendar feed and Listmonk account, and
verify the resulting reminders before relying on them. Contributions are also
welcome; see [CONTRIBUTING.md](CONTRIBUTING.md) for setup guidance and the
expected pull request details.

## Requirements

- Python 3.10 or later
- A Listmonk instance with an API account and one list per course code found in
  the calendar feed
- An ICS feed whose event descriptions contain exam information in a format
  recognized by the script

## Setup

1. Create and activate a virtual environment:

   ```sh
   python3 -m venv .venv
   source .venv/bin/activate
   ```

   On Windows, activate it with `.venv\Scripts\activate`.

2. Install the dependencies:

   ```sh
   python -m pip install -r requirements.txt
   ```

3. Copy `.env.example` to `.env` and set the ICS feed URL, Listmonk credentials,
   sender email address, and email links. Keep `.env` private; it is ignored by
   Git. For multiple feeds, create a `feeds.txt` file next to `main.py` with one
   `label URL` pair per line; when present, it takes precedence over `ICS_URL`.

4. Ensure Listmonk has a list for each course code used by the ICS feed. The
   course code is used to find the list that receives the reminder. The name of the list must match the course code exactly.

## Run

Run the notifier with:

```sh
python main.py
```

The script is intended to be run regularly by a scheduler such as cron or
systemd. It checks the feed each time it runs and starts campaigns only when a
reminder date matches the current date. Campaign names prevent the same
reminder from being started again on subsequent runs.

To check what a run would do without creating or sending anything, use:

```sh
python main.py --dry-run
```

A dry run still logs in to Listmonk and reads the lists and existing
campaigns, but only logs the reminders that would be started. It does not
send healthcheck pings.

Logs are written to `logs/` and old log files are removed after 30 days.
`HEALTHCHECK_URL` is optional; when set, the script sends start, success, and
failure pings to that endpoint.

## Configuration

See `.env.example` for all supported environment variables. Configure `ICS_URL`
unless you provide `feeds.txt`. `LISTMONK_URL`, `LISTMONK_USERNAME`,
`LISTMONK_PASSWORD`, and `SENDER_EMAIL` must also be configured. `TIMEZONE`
defaults to `Europe/Stockholm`, `LOG_LEVEL` defaults to `INFO`, and the other
link and healthcheck settings are optional.

## Calendar format

Events with explicit exam details are used; when those details are absent, the
script can infer exams from exam-hall events or re-examinations. It looks for a
course code in the description (for example, `SYSB23-26H`) and uses the event
summary if no code is found. Verify the calendar feed and resulting campaign
dates before relying on them; reminder dates are calculated from the event
start date.

