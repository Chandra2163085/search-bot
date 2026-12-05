# Search Bot

Search Bot is a single-operator Python application. It emails a daily technology digest and ranked job leads, and prepares supported application forms for human review. It uses SQLite for local operation and supports PostgreSQL with LangGraph's PostgreSQL checkpointer.

## Setup

```powershell
uv sync --locked
uv run playwright install chromium
Copy-Item .env.example .env
uv run python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())'
```

Put the generated key in `FERNET_KEY` and back it up securely. The key protects resume documents, parsed profiles, saved application values, review events, and checkpoints. Store the data directory on a private volume outside any shared or synced folder, make backups of the databases and key together, and restrict access to the terminal and data directory. Application review output contains personal data.

Set `GEMINI_API_KEY` from Google AI Studio in `.env`. Gemini 3.5 Flash-Lite ranks and summarizes results using text generation within your project's quota. Discovery reads RSS or Atom feeds and public Greenhouse, Lever, and Ashby boards. Set `SEARCH_PROVIDER=brave` and `SEARCH_API_KEY` to include web search results. The feeds and boards work without a search API key. Customize AI digest topics with `AI_NEWS_KEYWORDS` and set `AI_NEWS_EXCLUDE_KEYWORDS` to a JSON list of phrases to exclude, such as `["Claude Monet","Gemini exchange"]`. The standalone acronym AI matches uppercase text. [Google AI Studio API keys](https://aistudio.google.com/api-keys) ? [Gemini pricing](https://ai.google.dev/gemini-api/docs/pricing) ? [Greenhouse Job Board API](https://docs.greenhouse.io/job-board.html)

Configure SMTP in the same file. Both the daily digest and job summaries use the same SMTP settings. Each digest goes to the email address registered with `add-user`. Choose approved application hostnames in `APPLICATION_ALLOWED_HOSTS` as a JSON array. Include any ATS redirect destinations you have checked. Test your SMTP credentials before scheduling.

```powershell
uv run search-bot migrate
uv run search-bot add-user
uv run search-bot scheduler
```

Run the scheduler under a supervisor in production. It uses separate executors for discovery and email delivery. The defaults in the environment template are 08:00 and 09:00 Asia/Kolkata. At delivery time an unfinished search produces a short availability message. A completed late search is still stored. If the scheduler was offline at a scheduled time, run `digest-search --date YYYY-MM-DD` or `digest-deliver --date YYYY-MM-DD` explicitly.

For PostgreSQL set `DATABASE_URL` to a SQLAlchemy psycopg DSN and `CHECKPOINT_DSN` to a PostgreSQL driver DSN. Use the same database and encryption key across operator processes, and configure shared durable resume storage. Grant schema setup privileges for migration and first checkpointer initialization.

## Branch promotion

1. Branch from `Dev` for each change and open a pull request into `Dev`. Review the code and run CI before merging.
2. After testing in `Dev`, open a PR from `Dev` into `Stage`. Test the release candidate with staging data and test credentials.
3. After staging tests pass, open a PR from `Stage` into `Production`. Merge after review and CI pass.

In GitHub, require a pull request and the **Promotion path** and **Test suite** checks for all three branches. Require approval before merging and restrict bypasses and direct pushes. Use merge commits for promotions so Git preserves history between the long-lived branches. Keep production digest credentials out of staging and development.

## Daily digest on GitHub Actions

The **Daily digest** workflow searches for AI innovations at 08:00 and sends the digest at 09:00 Asia/Kolkata. In **Actions ? Daily digest ? Run workflow**, choose **search** or **deliver** to run either job on demand. GitHub may delay scheduled runs. If the search is still running at delivery, the bot sends the availability message. A late search stores its results without sending a second email.

Set Production as the GitHub default branch. The daily digest runs only from Production. Add these repository secrets under **Settings → Secrets and variables → Actions**:

- `DIGEST_DATABASE_URL` is the connection URL for a dedicated hosted PostgreSQL database, using `postgresql+psycopg://` and the provider's TLS settings. This database preserves delivery history and prevents duplicate sends across runs.
- `DIGEST_RECIPIENT` is the email address that receives the digest.
- `DIGEST_CONFIG` is multiline dotenv configuration. Start with `.env.example`, fill in the SMTP settings and discovery configuration, and adjust the feeds if needed. The workflow sets the database URL, data directory, and timezone separately. The digest does not need the local résumé files, checkpoints, or encryption key.

Run **search** and then **deliver** manually to verify SMTP delivery before disabling any local digest tasks. The GitHub run log records whether SMTP accepted the message. The Streamlit dashboard requires a web host if you want to access it by URL.

## Job search in Streamlit

With `FERNET_KEY` and `GEMINI_API_KEY` set in `.env`, launch the local job search form:

```powershell
uv run streamlit run streamlit_app.py --server.address 127.0.0.1
```

Enter your contact details, experience, target role, and preferred location, then upload a PDF, DOCX, or TXT resume. The app sets up the database on the first search and uses your email address to identify your profile. Results appear in the browser, and enabling **Email me the results** sends them using the SMTP settings in `.env`.

## Job search and application

```powershell
uv run search-bot search-jobs --user 1 --role "Backend Engineer" --years 4 --location "Bengaluru or remote in India" --resume .\resume.pdf
uv run search-bot list-jobs 1
uv run search-bot application-start 1 --interactive
```

Use the IDs returned by each command. Resume import accepts PDF, DOCX and UTF-8 text. PDF pages need a text layer. Use `--profile` with an optional local JSON file to correct inferred fields such as `phone`, `linkedin`, and `skills`, or `--resume-id` to reuse an import. Discovery sends role, experience, location and skills to the search model. The resume file and contact profile stay local until application preparation. An allowed application site may upload the resume as soon as its upload field is filled.

Review the pending fields and actions printed in the private terminal. Enter a JSON response at the hidden prompt, for example `{"action":"answer","answers":{"notice_period_days":30}}`. Application edits use `edit` with the same answer format. Enter `{"action":"approve"}` only after checking the latest review. Work-authorization answers should be checked at every review. `cancel` ends the run without clicking submit.

For headful portal work, set `BROWSER_HEADLESS=false` and use `--interactive` or `application-attach THREAD_ID`. Complete presentation-specific controls or a CAPTCHA in the visible browser, then choose `manual` when offered. A CAPTCHA token must be present before the workflow offers approval. Reopened browsers rehydrate supported controls from stored answers. File and custom controls may need human action again after expiry or restart. The generic adapter targets visible, single-page HTML applications with one final submit control. Login-only, embedded, multi-step or unsupported forms may need direct manual handling.

For separate invocations, use `application-status THREAD_ID`, then `application-resume THREAD_ID INTERRUPT_ID`. The interrupt ID ties the reply to the pending review. `application-recover THREAD_ID` retries a checkpointed node after an execution error. A changed portal, control value or submission target triggers a fresh review. Known answers persist per user across openings.

## Delivery and recovery

- RSS and Atom entries require a timezone-aware publication time. Brave publication timestamps without an offset are interpreted as UTC. If a Brave publication timestamp is unavailable or unparseable, the digest can use Brave's timezone-aware fetch timestamp within the digest window. Jobs use links from the employer boards and optional search provider. Job results need location evidence and a match score of at least `MIN_JOB_MATCH_SCORE`, which defaults to 0.5.
- Digest email retries temporary SMTP rejections and connection failures before transmission. Run `digest-status --date YYYY-MM-DD` to inspect recorded status and the SMTP Message-ID. `sent` means the SMTP server accepted the message. For ambiguous sends, check your SMTP provider using the Message-ID. The scheduler skips automatic resends in that case.
- On an existing installation, rerun `search-bot migrate` before starting the scheduler. Previous delivery records stay in the database.
- The application workflow records a durable submission claim before clicking. An ambiguous portal response leaves an audit event and stops automated retries. Verify the application directly with the portal. The append-only event trail stores encrypted field values alongside the action and review identifiers.

## Tests

```powershell
uv run pytest
```

Tests use temporary databases, fake messaging and search clients, and a localhost Playwright fixture. The browser test requires the Chromium installation from setup.

