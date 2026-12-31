# Internship application workflow

Finds new internship postings every day, ranks them against my experience, drafts answers that cite their sources, and fills in the application form. I check every form and press Submit myself.

I built it for my own job search and use it for real applications. The interface and the code comments are in Chinese.

**Stack:** Python, LangGraph, PostgreSQL with pgvector (Supabase), Playwright, Streamlit, GitHub Actions, a Chrome extension (Manifest V3), and an LLM behind an OpenAI-compatible API.

## What it looks like

The people, companies and text in these screenshots are made up.

**Ranking.** Each required skill points to the experience that covers it and to the sentence in the posting that asks for it. Skills I have only used in a course count half.

![A ranked posting with the reasons for its score](docs/images/ranking.png)

**Drafts.** Every sentence cites a fact about me (F) or a sentence from the posting (J). Code checks the citations before I see the draft.

![A drafted answer with its sources listed below](docs/images/draft.png)

**Form filling.** On Workday, a browser extension fills the page I have open. Green was filled and read back. Orange needs my attention: the city on the form differs from my profile, so it was left alone, and the last answer was inferred from my work history.

![The extension filling a Workday page](docs/images/extension.png)

## How it works

```mermaid
%%{init: {"flowchart": {"wrappingWidth": 340}}}%%
flowchart TB
  subgraph cloud["GitHub Actions, once a day"]
    A["Collect postings from the SimplifyJobs list<br/>and from Greenhouse and Ashby job boards"]
    B["Filter by term, location, degree and age"]
    C["Read descriptions, score them,<br/>extract requirements with the LLM"]
    A --> B --> C
  end
  C --> DB[("Postgres + pgvector")]
  subgraph mine["My computer"]
    UI["Streamlit UI<br/>choose, answer, review"]
    W["Worker for Greenhouse and Ashby<br/>LangGraph + Playwright"]
    X["Chrome extension for Workday<br/>+ local service"]
    P["profile.yaml<br/>personal details"]
  end
  DB <--> UI
  DB <--> W
  DB <--> X
  P --> W
  P --> X
  W --> F["Filled form: I check it and submit"]
  X --> F
```

1. **Collect and filter.** Rules decide what I could apply for at all: term, country, field, degree level, graduation date, and nothing older than 60 days.
2. **Rank.** A rough score picks which descriptions are worth an LLM call. The LLM then extracts the requirements, and the final score is (0.35 × required skills + 0.10 × nice-to-have skills + 0.35 × semantic similarity + 0.20 × recency) × a weight for the type of role.
3. **Answer.** Each form field goes through the same steps: rules, my saved details, answers I gave before, and only then the LLM, which sees the question but never my personal details. If nothing fits, the app asks me once and remembers.
4. **Draft.** Hybrid search (full text and vectors, merged with reciprocal rank fusion) picks the relevant experience for an open question. The LLM writes a draft, code checks it, and a failed draft is rewritten, up to three attempts.
5. **Fill.** The LangGraph workflow pauses for my answers and again for my review. Its state lives in Postgres, so the worker can be stopped and restarted between steps. After I approve, it fills the form and waits for me to submit.

## Numbers

From real use, 15 to 31 December 2026. The samples for forms and drafts are small.

| What | Result |
|---|---|
| Postings collected | 7,246, of which 5,224 were filtered out |
| Descriptions read, for the postings kept | 1,696 of 2,022 (84%) |
| Requirement extraction | 190 postings, about 1,800 tokens each, 1.6 s median |
| Applications sent with it | 4 through the worker (Greenhouse, Ashby), 2 with the extension (Workday) |
| Submission detected without my help | 4 of 4 worker applications |
| Fields filled by the worker on those forms | 60 of 70 |
| Extension, first real form | 29 of 34 fields; the rest were left empty and marked |
| Extension, second real form | personal details 11 of 11, work and education 22 of 24, disclosures 3 of 3, company questions 2 of 10 |
| Open questions with a draft that passed the check | 40 of 42 within three attempts, 15 on the first |
| LLM tokens used in total | about 640,000 |

## Design decisions

**Code decides and the LLM fills gaps.** The path through the workflow, eligibility, scoring and choosing an option in a dropdown are all plain code. The LLM does three jobs: extract requirements, classify questions the rules do not recognise, and write drafts. An extracted skill is kept only if it appears in the posting.

**Drafts have to show their sources.** The check rejects sentences without a citation, numbers, skills or names that are not in the cited text, and claims about me that cite only the job posting. My first version of that last rule was too strict and blocked honest sentences such as "I have not used Power BI yet". It now applies only to sentences that claim experience.

**Is retrieval worth it with only 26 experience cards?** All of them fit in one prompt, so I compared the two on 18 drafts each. Retrieval passed the check 13 times and sending every card 14 times, but retrieval used 41% fewer tokens (1,741 against 2,966 per draft). In a blind comparison of 7 pairs I preferred retrieval 5 times. I kept it, knowing the sample is small.

**Knowing whether an application went through.** Text like "thank you for your interest" also appears on forms that have not been submitted. The worker needs both a successful request to the platform's submission endpoint and the confirmation page. If it sees only the request, it asks me instead of guessing, because a wrong "not submitted" would make me apply twice.

**A browser extension for Workday.** Workday needs an account for each company, and an automated browser was stopped by a bot check on all four postings I tried. I did not try to get around that. The extension runs in my own browser after I log in, and asks a service on my computer for values. That service accepts only requests with the right Host header, extension origin and token.

**Little access for the cloud job.** The daily job connects with a database role that cannot read my answers, drafts or applications, or the text of my experience cards.

## Privacy and limits on automation

- My name, contact details and address, and my answers to legal and demographic questions, stay in a file on my computer. They are not stored in the database or sent to the LLM. `python -m workflow.tools.canary` searches both for them.
- My experience cards, saved answers to ordinary questions and the job descriptions do go to the database, and the parts needed for a draft go to the LLM.
- The program never presses Submit, logs in, solves a CAPTCHA, ticks "I agree", or hides that a browser is automated.
- Read the terms of the sites you use it on. They differ, and some restrict automation.

## What it does not do yet

- **The ranking is not learned.** The weights above are hand-set. I plan to train a logistic regression on my own labels, but the 42 labels so far all come from the top of the list, and a model trained on those would not know what a poor match looks like.
- **Some platforms are manual.** Lever puts a CAPTCHA on submission. For Lever and company sites, the app keeps a list with drafts and a timer, and I fill in the form.
- **Workday wording varies.** If no option matches my answer, the field stays empty and I choose. The last row of the extension results shows how much this matters for company questions.

## Running it

You need Python 3.11, a Postgres database with pgvector (I use Supabase), and an API key for an OpenAI-compatible LLM. The defaults are for Alibaba Cloud Model Studio.

```bash
python -m venv .venv                      # then activate it
pip install --require-hashes -r requirements-local.lock
playwright install chromium

cp .env.example .env                      # fill in DATABASE_URL, DASHSCOPE_API_KEY and LLM_MODEL
mkdir local
cp docs/example/*.yaml local/             # replace the made-up details with yours

python -m workflow.db migrate             # create the tables
python -m workflow.settings push          # store the job criteria
python -m workflow.rag.cards import       # store the experience cards
python -m workflow.discover               # first run; reading everything can take several runs
```

Then start the parts you need:

```bash
python -m streamlit run app/main.py       # the interface
python -m workflow.worker                 # drafts answers; fills Greenhouse and Ashby forms
python -m workflow.assist                 # local service for the Workday extension
```

**Extension:** open `chrome://extensions`, turn on developer mode, choose "Load unpacked" and select the `extension` folder. Paste the token from `local/assist/token.txt` into the page that opens.

**Daily run:** run `python -m workflow.db discover-password`, then add `DISCOVER_DATABASE_URL` and `DASHSCOPE_API_KEY` as repository secrets and `LLM_MODEL` as a repository variable. The schedule is in `.github/workflows/discover.yml`.

The `TRACKER_*` settings connect to a separate application tracker of mine. Without them, applications are not checked against or added to a tracker.

## Tests

```bash
pip install --require-hashes -r requirements-local.lock -r requirements-dev.lock
export TEST_DATABASE_URL=postgresql://postgres:postgres@localhost:5432/postgres   # an empty local database; the tests wipe it
pytest -m "not browser"
pytest -m browser
```

There are more than 700 tests. The browser tests use a real Chromium with made-up forms and no network access. Both groups run in CI on every push.

## Layout

| Folder | Contents |
|---|---|
| `workflow/` | collecting, ranking, extraction, retrieval, the application workflow and the local service |
| `app/` | Streamlit pages |
| `extension/` | Chrome extension for Workday |
| `db/migrations/` | tables, hybrid search function, roles and row-level security |
| `prompts/` | the three LLM prompts |
| `tests/` | tests and made-up form pages |
