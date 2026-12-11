# CivicVoice - citizen reporting platform

Citizens report problems in their county or village (roads, water, health, security, waste, power,
schools, child protection, corruption...) to the responsible authorities and track them until fixed.

Stack: Python 3 / Flask, MySQL (PyMySQL), HTML, CSS, a little vanilla JavaScript.

## Quick start

1. Install MySQL 5.7+ or 8.x (or MariaDB) and make sure it is running.
2. Install dependencies:

       python -m venv venv
       source venv/bin/activate          # Windows: venv\Scripts\activate
       pip install -r requirements.txt

3. Set your database login (defaults: host localhost, user root, empty password, database civicvoice):

       export DB_USER=root
       export DB_PASSWORD=your_password
       export SECRET_KEY=some-long-random-string

   (Windows PowerShell: `$env:DB_PASSWORD="your_password"`)

4. Run it. The database, tables and starter data are created automatically:

       python app.py

5. Open http://localhost:5000

You can also import `schema.sql` by hand, but app.py does it for you.

## Demo accounts (created on first run)

| Role      | Email                      | Password      |
|-----------|----------------------------|---------------|
| Admin     | admin@civicvoice.local     | Admin@1234    |
| Officer   | officer@civicvoice.local   | Officer@1234  |
| Citizen   | citizen@civicvoice.local   | Citizen@1234  |

Before going live set `SEED_DEMO_USERS=0` on a fresh database (or delete these users) and set `SECRET_KEY`.

## Features

Citizens and guests
- Report as guest (no account), anonymously, or logged in; public or private reports
- Category, severity, county, village, landmark, GPS capture, up to 5 photos (validated by file signature)
- Live "already reported?" suggestions to reduce duplicates
- Tracking code (CV-XXXXXXXX) with a public progress timeline
- Dashboard, follow/unfollow, upvote, comments, add more photos, withdraw a report
- Confirm the fix with a 1-5 star rating, or re-open a report that is not solved
- Notifications, profile, password change and reset, emergency contacts page, hotspots page

Authority officers
- Queue scoped to their county and department, filters, sorting, bulk actions, CSV export
- Claim or assign reports, change status (with allowed transitions), priority, severity, deadline
- Public updates and internal notes, resolution photos, performance table, trend chart
- Automatic response deadlines per category, emergency flagging, automatic escalation of overdue reports

Administrators
- Dashboard with analytics by county, department and status
- Manage users and roles, counties, departments, categories (with response times), announcements,
  emergency contacts, site settings
- Moderation (hide/restore/delete reports and comments, spam detection by IP) and full audit log

Security
- Password hashing, login lockout after 5 failed attempts, CSRF protection on every POST,
  per-IP report rate limit, safe CSV export, upload validation, role checks on every route

## Notes

- Password reset has no mail server: the reset link is shown on screen and logged (demo mode).
  Set `SHOW_RESET_LINK=0` and add email sending in `forgot_password()` for production.
- Uploaded photos are stored in `uploads/`.
- For production run behind gunicorn/nginx with HTTPS, e.g. `gunicorn -w 3 app:app`
  (call `init_db()` once first: `python -c "import app; app.init_db()"`).
- Emergency numbers shipped are Kenyan defaults; edit them in Admin > Emergency contacts.
