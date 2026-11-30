# Quizbot

Telegram Web App for managing question banks and publishing quizzes. The FastAPI
application is in `api/index.py`; PDF import/export helpers are in `api/`.

Configure `BOT_TOKEN` and `DATABASE_URL` in the deployment environment. The
application accepts Telegram Web App authentication data for up to 24 hours
after Telegram issues it; reopen the Web App if a session has expired.
After deploying webhook changes, call `/api/setup_webhook` once to register
Telegram's required webhook secret token.

Install dependencies with `pip install -r requirements.txt`. Run the available
Python tests with `python -m unittest discover -s tests`.
