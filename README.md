# Quizbot

Telegram Web App for managing question banks and publishing quizzes. The FastAPI
application is in `api/index.py`; PDF import/export helpers are in `api/`.

Configure `BOT_TOKEN` and `DATABASE_URL` in the deployment environment. Set
`OWNER_ID` to the intended owner's numeric Telegram user ID when initializing a
new database. A new database will not assign ownership to its first visitor;
existing databases continue using their stored owner ID. The application accepts
Telegram Web App authentication data for up to 24 hours
after Telegram issues it; reopen the Web App if a session has expired.
After deploying webhook changes, open the Mini App in Telegram as the owner,
go to **مركز التشخيص**, and choose **إعداد اتصال تيليجرام**. This authenticated
action registers Telegram's webhook and command menu. Configure the public
HTTPS URL with `APP_BASE_URL` (or the platform-specific URL setting); webhook
and health-check URLs use configured deployment URLs rather than request host
headers.

Collective quizzes are created from MCQ and written questions in the web app.
Their `t.me` deep links let any Telegram user start a private quiz session.
Written questions default to the traditional spoiler-and-self-assessment
delivery; a quiz can instead show an inline “عرض الإجابة” button that opens the
reference answer only to the clicking participant and separately records
“أيوة حليته / محلتوش”. Batch publishing supports the same per-job choice for
its selected group or private destination. Existing quizzes and jobs retain the
traditional method by default.
Participants can retry, while dashboard statistics use each participant's best
completed score. Grant admins the **Manage collective quizzes** permission to
create quizzes and view participant results. A quiz can run without a timer;
then each question stays open until the participant answers or sends `/stop`.
With a timer, unanswered questions are skipped when time expires. `/stop` ends
the participant's latest active attempt. Configure the webhook from the owner's
diagnostics page after deploying so Telegram receives poll updates and
registers the `/start` and `/stop` commands.

Response tracking can be enabled per collective quiz or publishing job. When
enabled for a publishing job, the dashboard shows named poll answers and polls
are non-anonymous, so group members can also see who voted and which option they
selected. Channels are rejected because Telegram does not provide voter
identities for channel polls. Written questions sent as publishing jobs include
a yes/no self-assessment poll when tracking is enabled. Collective quizzes run
in a separate private chat for each participant, so their answers are visible
to the owner in the dashboard but not to other participants. Telegram does not
report who opened a poll without voting, so only submitted answers are listed.

Install dependencies with `pip install -r requirements.txt`. Run the available
Python tests with `python -m unittest discover -s tests`. CI runs the same
suite on every push and pull request (`.github/workflows/tests.yml`), and the
Azure deploy workflow only builds/deploys after its test job passes.

PDF bank exports bundle the OFL-licensed Amiri font (Regular + Bold, with its
license) under `api/fonts/`, so Arabic text renders correctly even on hosts
without system Arabic fonts. The fonts are subset to Latin, Arabic (including
presentation forms), punctuation, and common symbols, and stored as base64
text (`Amiri-*.ttf.b64`); the exporter decodes them at runtime, so no font
download or system package is needed locally, in CI, or on Azure. To
regenerate them from an upstream Amiri release, run e.g.
`python -m fontTools.subset Amiri-Regular.ttf --output-file=Amiri-Regular.ttf
--unicodes="U+0020-007E,U+00A0-00FF,U+0100-017F,U+0600-06FF,U+0750-077F,U+08A0-08FF,U+2000-206F,U+20A0-20BF,U+2100-214F,U+2190-21FF,U+2200-22FF,U+FB50-FDFF,U+FE70-FEFF"
--layout-features='' --no-hinting --notdef-glyph --notdef-outline
--recommended-glyphs --name-IDs='' --no-glyph-names`, then base64-encode the
result into `api/fonts/Amiri-Regular.ttf.b64` (same for Bold). Dropping a full
`Amiri-Regular.ttf`/`Amiri-Bold.ttf` into `api/fonts/` also works and takes
precedence; those files are git-ignored.

## Deploy to Azure App Service

Create a **Linux Web App** with the Python 3.12 runtime, and connect its
Deployment Center to this repository's `main` branch. Set this startup command
in the Web App's Configuration:

```sh
python -m uvicorn api.index:app --host 0.0.0.0 --port 8000
```

In **Configuration > Application settings**, add:

- `BOT_TOKEN`: the Telegram bot token.
- `OWNER_ID`: the intended owner's numeric Telegram user ID; required when
  initializing a database that has no stored owner.
- `DATABASE_URL`: the PostgreSQL connection URL. The app can continue using its
  existing database; make sure that database accepts connections from Azure
  before switching the web app, and do not point at a new empty database unless
  you have migrated the data.
- `APP_BASE_URL` (optional): the app's public HTTPS URL, such as
  `https://<app-name>.azurewebsites.net`. Azure's `WEBSITE_HOSTNAME` is used
  automatically when this setting is omitted. Set this explicitly when using a
  custom domain.

Save the settings and restart the Web App. Open the Mini App in Telegram as the
owner, go to **مركز التشخيص**, and select **إعداد اتصال تيليجرام** to register
the webhook and Web App URL. Keep `BOT_TOKEN` and `DATABASE_URL` in Azure
Application settings; never commit them to the repository.
