# Design notes

How the program works inside, why it is built this way, and how it has done so far. To install and use it, see the [README](../README.md).

## Steps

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

Cited is not the same as good. Of 74 drafts that had passed, 58 repeated seven or more words in a row from the posting. The check now also rejects copied passages and drafts where more than half of the sentences cite only the posting, and the prompt asks for answers built on what I have done.

![A drafted answer with its sources listed below](images/draft.png)

*Made-up data. F marks a fact about the applicant, J a sentence from the job posting.*

**Is retrieval worth it with only 26 experience cards?** All of them fit in one prompt, so I compared the two on 18 drafts each. Retrieval passed the check 13 times and sending every card 14 times, but retrieval used 41% fewer tokens (1,741 against 2,966 per draft). In a blind comparison of 7 pairs I preferred retrieval 5 times. I kept it, knowing the sample is small.

**Knowing whether an application went through.** Text like "thank you for your interest" also appears on forms that have not been submitted. The worker needs both a successful request to the platform's submission endpoint and the confirmation page. If it sees only the request, it asks me instead of guessing, because a wrong "not submitted" would make me apply twice.

**A browser extension for Workday.** Workday needs an account for each company, and an automated browser was stopped by a bot check on all four postings I tried. I did not try to get around that. The extension runs in my own browser after I log in, and asks a service on my computer for values. That service accepts only requests with the right Host header, extension origin and token.

**Little access for the cloud job.** The daily job connects with a database role that cannot read my answers, drafts or applications, or the text of my experience cards.

## What it does not do yet

- **The ranking is not learned.** The weights above are hand-set. I plan to train a logistic regression on my own labels, but the 42 labels so far all come from the top of the list, and a model trained on those would not know what a poor match looks like.
- **Some platforms are manual.** Lever puts a CAPTCHA on submission. For Lever and company sites, the app keeps a list with drafts and a timer, and I fill in the form.
- **Workday wording varies.** If no option matches my answer, the field stays empty and I choose. The last row of the extension results shows how much this matters for company questions.
