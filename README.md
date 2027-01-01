# Internship Application Workflow

Collects internship postings every day, ranks them against your experience, drafts answers that cite their sources, and fills in application forms. You check every form and press Submit yourself.

It runs on your own computer, with a Postgres database and an optional daily job on GitHub Actions. The interface is in Chinese.

![A ranked posting with the reasons for its score](docs/images/ranking.png)

*Made-up data. Each required skill points to the experience that covers it and to the sentence in the posting that asks for it.*

## Who it is for

Use it if:

- you are looking for a software, AI or data internship, mainly in the US;
- you can run Python from a command line and set up a Postgres database;
- you want to read each application before it goes out.

It is not meant for full-time jobs, for other fields, or for sending applications in bulk. Postings come from the [SimplifyJobs Summer 2027 list](https://github.com/SimplifyJobs/Summer2027-Internships) and from the Greenhouse and Ashby job boards of companies on that list.

What it does depends on the platform:

| Platform | Filling in the form | Submitting |
|---|---|---|
| Greenhouse, Ashby | The worker opens the form in a browser and fills it | You |
| Workday | The Chrome extension fills the page you have open | You, after logging in yourself |
| Lever, company sites | You fill it in. The app prepares drafts for open questions | You |

## Architecture

What happens to one posting, from being found to being sent. **Orange steps are yours, blue steps are done by the program.**

<img src="docs/images/architecture.png" alt="The path of one posting: collected, filtered and scored every day; chosen by you; filled in by the worker, the extension or you, depending on the site; submitted by you" width="620">

These are the parts behind it:

| Part | Runs on | Started with | Steps |
|---|---|---|---|
| Daily collection | GitHub Actions, or your computer | `workflow.discover` | 1 to 3 |
| Interface | Your computer | `app/main.py` | 4, and answering and approving in 5 |
| Worker | Your computer | `workflow.worker` | 5 for Greenhouse and Ashby, and all drafts for the manual list |
| Chrome extension and local service | Your Chrome and your computer | `workflow.assist` | 5 for Workday |
| Postgres database | Supabase or your own | | Keeps jobs, scores, experience cards, drafts and the progress of each application, so the other parts can share them |
| `local/profile.yaml` | Your computer | | Keeps your personal details. Only programs on your computer read it; it is not uploaded |

The code is organised like this:

| Folder | Contents |
|---|---|
| `workflow/` | Collecting, filtering, ranking, drafting, form filling, the worker and the local service |
| `app/` | Pages of the Streamlit interface |
| `extension/` | Chrome extension for Workday |
| `db/migrations/` | Tables, search function, roles and row-level security |
| `prompts/` | The three LLM prompts |
| `data/skill_taxonomy.yaml` | Skill names the program recognises |
| `docs/example/` | Example files for your own details |
| `local/` | Your own files. You create this folder; git ignores it |

[docs/design.md](docs/design.md) explains how it works inside, why, and how well it has done so far.

## Requirements

- Python 3.11
- PostgreSQL with the `pgvector` extension. Supabase works; CI uses the `pgvector/pgvector:pg17` image.
- An API key for Alibaba Cloud Model Studio (DashScope). Without one, nothing is scored for the ranking page and no drafts are written.
- Google Chrome, only for the Workday extension

It is used on Windows 11 and tested on Ubuntu. macOS has not been tried.

## Installation

The commands work in bash and in PowerShell, except where noted. Run them from the project folder.

**1. Get the code and install the packages**

```bash
git clone https://github.com/highingbro/resume-workflow.git
cd resume-workflow
python -m venv .venv
source .venv/bin/activate            # PowerShell: .venv\Scripts\Activate.ps1
pip install --require-hashes -r requirements-local.lock
playwright install chromium          # Linux: playwright install --with-deps chromium
```

**2. Create your own files**

```bash
cp .env.example .env
mkdir local
cp docs/example/*.yaml local/
```

Then edit:

- `.env`: set `DATABASE_URL`, `DASHSCOPE_API_KEY` and `LLM_MODEL`.
- `local/profile.yaml`: your contact details, school, jobs, the path to your resume, and your answers to questions such as work authorization.
- `local/job_criteria.yaml`: terms, graduation month, and how much you want each type of role.
- `local/experience_cards.yaml`: one card for each thing you have done. Scores and drafts use only what is on these cards.

**3. Create a file for past applications**

The worker checks every job against a SQLite file of past applications, and an application fails if that file is missing. I use the database of a separate tracker. Without one, create an empty file:

```bash
python -c "import sqlite3; sqlite3.connect('local/tracker.db').execute('create table applications (company text, role text, url text, apply_url text, ats text, external_id text)')"
```

Set `TRACKER_DB_PATH=local/tracker.db` in `.env`.

**4. Set up the database**

```bash
python -m workflow.db migrate
python -m workflow.settings push
python -m workflow.rag.cards import
```

**5. Collect postings for the first time**

```bash
python -m workflow.discover
```

A run stops after 35 minutes at most. The first time there is more to read than fits in one run, so run it again; it continues where it stopped.

## Starting it

| Command | What it does | When you need it |
|---|---|---|
| `python -m streamlit run app/main.py` | Opens the interface at http://127.0.0.1:8501 | Always |
| `python -m workflow.worker` | Writes drafts and fills Greenhouse and Ashby forms | To draft and apply |
| `python -m workflow.assist` | Answers the Chrome extension on `127.0.0.1:8765` | For Workday |

Each one keeps running in its own terminal. Stop it with Ctrl+C.

### Applying to a job

1. On **今日排名** (today's ranking), click **要投** (apply) or **不投** (skip).
2. For Greenhouse and Ashby, the worker reads the form. Answer what it asks on **待回答问题** (questions), then check everything and approve it on **审核队列** (review).
3. A browser window opens with the form filled in. Check it, submit it, and keep the window open until the app shows 已提交 (submitted).
4. Jobs on other platforms go to **手动投递清单** (manual list), with drafts you can copy. Click **投完了** (done) after you apply.

### Installing the Workday extension

1. Start `python -m workflow.assist`.
2. Open `chrome://extensions`, turn on **Developer mode**, click **Load unpacked** and choose the `extension` folder.
3. Paste the contents of `local/assist/token.txt` into the page that opens, and click the button to save and test the connection.

On a Workday application, log in and use the panel on the right of each page:

- **填这一页** fills the page. Green fields were filled and checked. Orange ones need your attention.
- **记住这一页** saves the answers you typed yourself, so the same question is filled in next time.
- On the Review page, **存一份这份申请** saves a copy to `local/submitted/`.

![The extension filling a Workday page](docs/images/extension.png)

## Configuration

### `.env`

| Name | Required | Meaning |
|---|---|---|
| `DATABASE_URL` | Yes | Postgres connection for programs on your computer. For Supabase, use the session pooler (port 5432) with the `postgres` role |
| `DASHSCOPE_API_KEY` | For ranking and drafts | LLM key |
| `LLM_MODEL` | For ranking and drafts | Model name, such as `deepseek-v4.1-flash` |
| `LLM_BASE_URL` | No | Another DashScope address, for example for the international site |
| `TRACKER_DB_PATH` | To apply with the worker | SQLite file of past applications, see step 3 |
| `TRACKER_REPO_DIR`, `TRACKER_PYTHON`, `TRACKER_DATA_DIR` | No | For my own tracker program. Leave them empty |
| `DISCOVER_DATABASE_URL` | For the daily job | Written by `python -m workflow.db discover-password` |
| `PROFILE_PATH` | No | Where your details are. Default: `local/profile.yaml` |
| `LOG_LLM_REQUESTS` | No | `true` saves every LLM request to `local/llm_requests/` |

### Your files in `local/`

| File | After a change |
|---|---|
| `profile.yaml` | Nothing. It is read each time |
| `job_criteria.yaml` | Run `python -m workflow.settings push` |
| `experience_cards.yaml` | Run `python -m workflow.rag.cards import --overwrite`, or edit the cards on the **经历库** page instead |

### Limits in `workflow/config.py`

| Name | Default | Meaning |
|---|---|---|
| `DISPLAY_TOP_N` | 10 | Jobs shown on the ranking page |
| `MAX_PER_COMPANY` | 5 | Most jobs from one company, counting those you already chose to apply to |
| `MAX_AGE_DAYS` | 60 | Older postings are ignored |
| `LLM_TOP_K` | 30 | How many of the best matches the LLM reads |
| `LLM_TOKEN_CAP` | 1,000,000 | LLM calls stop near this total for each model |
| `TIME_BUDGET_MIN` | 35 | Longest run of `workflow.discover`, in minutes |

## Deployment

Only the daily collection runs in the cloud. The interface, worker and local service handle your personal details and listen only on your own computer, so do not put them on a server.

To run the collection every day on GitHub Actions:

1. Fork the repository and enable Actions in your fork.
2. Run `python -m workflow.db discover-password`. It creates a password for a database role with limited access and writes `DISCOVER_DATABASE_URL` to `.env`.
3. In the repository settings, add the secrets `DISCOVER_DATABASE_URL` and `DASHSCOPE_API_KEY`, and the variable `LLM_MODEL`.
4. Start the `discover` workflow once by hand to check it. After that it runs daily at 14:37 UTC; change the time in `.github/workflows/discover.yml`.

The logs contain only counts and error types. Anyone can read them if the repository is public.

To update: pull the new code, install the packages again, and run `python -m workflow.db migrate`. If the extension changed, also restart `workflow.assist` and reload the extension and any open Workday page.

## FAQ

**The ranking page is empty.**
Jobs appear after the LLM has read them. Check that `workflow.discover` has run and that `DASHSCOPE_API_KEY` and `LLM_MODEL` are set. If the option above the list shows only some platforms, switch it to 全部 (all). Then click 立即补抓 JD.

**An application fails with "没有填 TRACKER_DB_PATH".**
Do step 3 of the installation.

**The manual list says an application could not be added to the tracker.**
This is expected without a tracker program. The application itself is not affected.

**The LLM quota is used up.**
Scoring and drafting stop near `LLM_TOKEN_CAP`. Set another model in `.env`, and in the GitHub variable if you use the daily job. If your key has a higher limit, raise `LLM_TOKEN_CAP`.

**Can I use another LLM provider?**
It has only been used with DashScope. Requests go to `/chat/completions` in the OpenAI format but include DashScope's `enable_thinking` field, which other providers may reject. You would change that in `workflow/llm/client.py`.

**The extension cannot connect.**
Start `python -m workflow.assist`. If it says port 8765 is in use, another copy is probably running. If the token is refused, paste `local/assist/token.txt` again.

**The extension left a field empty.**
None of the site's options matched your details, so it did not guess. Choose one yourself.

**I closed the worker while a form was open.**
Start it again. Other steps continue on their own. For a form that was being filled, the app asks whether you had already submitted it.

**The daily job stopped running.**
GitHub turns off scheduled workflows in public repositories after 60 days without activity. Enable the workflow again on the Actions page.

**How do I use it for another year?**
Change the terms in `local/job_criteria.yaml` and `LISTINGS_URL` in `workflow/sources/simplify.py`. The new list must have the same format.

**Importing cards fails with "词表里没有".**
The skill name is not in `data/skill_taxonomy.yaml`. Use a name from that file or add yours.

## Privacy

- Your name, contact details and address, and your answers to legal and demographic questions, stay in `local/`. They are not stored in the database or sent to the LLM. To check, run `python -m workflow.tools.canary`; it also covers LLM requests if `LOG_LLM_REQUESTS` was on.
- Experience cards, saved answers to ordinary questions, drafts and job descriptions are stored in your database. The parts needed for a draft are sent to the LLM.
- The program never presses Submit, logs in, solves a CAPTCHA or ticks "I agree".
- Some sites restrict automation. Read their terms before you use it there.

## Development

```bash
pip install --require-hashes -r requirements-local.lock -r requirements-dev.lock
export TEST_DATABASE_URL=postgresql://postgres:postgres@localhost:5432/postgres
pytest -m "not browser"
pytest -m browser
```

`TEST_DATABASE_URL` must be an empty database on your own computer: the tests delete everything in it. In PowerShell, set it with `$env:TEST_DATABASE_URL = "..."`.
