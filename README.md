# ClickCert

**A full-stack study app for the California LCSW Law & Ethics exam.** ClickCert pairs focused practice and timed mock exams with a dashboard that shows what a learner has practiced, where their scores are moving, and where they need more evidence. Readiness checks are study signals, not a prediction of passing the official exam.

![ClickCert dashboard with a readiness checklist, study activity, and mock-exam score trends](docs/images/dashboard.png)

*All screenshots were captured from the running showcase with a fictional learner, questions, and scores.*

## What the app does

- **Focused practice:** Choose an outline section, answer or skip items, review the rationale, and leave optional feedback.
- **Timed mock exams:** Work through 75 items in 90 minutes. Answers autosave, review flags persist while an attempt is active, and the server controls the deadline. Answer keys stay hidden until submission.
- **Study analytics:** See the counts behind each percentage, compare completed mocks, and distinguish skips from incorrect answers. Small samples are marked as insufficient rather than treated as zero performance.
- **Content revisions:** A question can change without rewriting old feedback or exam results. Attempts retain the exact questions and revisions they used.

| Practice feedback | Timed exam · dark mode |
| --- | --- |
| [![Fictional practice prompt with a highlighted answer and expanded explanation](docs/images/practice.png)](docs/images/practice.png) | [![Mock exam with a countdown, review flag, and question navigator](docs/images/mock-exam.png)](docs/images/mock-exam.png) |

<details>
<summary>See the exam analytics breakdown</summary>

![Analytics showing correct answers, attempted items, accuracy, and skips by section](docs/images/analytics.png)

</details>

## Try it locally

On macOS or Linux with Python 3.12 or newer:

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python run_demo.py
```

Open [the local demo](http://127.0.0.1:8000/_showcase/start) to enter as a fictional learner. The demo binds only to loopback, creates a temporary SQLite database, and ignores `.env` and live provider settings. No account setup, real question bank, or API keys are needed. Stop it with `Ctrl+C`; the temporary database is removed on normal shutdown. Use `--port 8001` if port 8000 is busy.

## How it’s built

| Area | Code |
| --- | --- |
| Server-rendered UI with selective client-side interactions | [Flask routes](app.py), [Jinja templates](templates/), [CSS and JavaScript](static/) |
| Timed exams, autosave, and consistent terminal state | [Attempt lifecycle](attempt_lifecycle.py) |
| Practice coverage and score breakdowns | [Dashboard metrics](dashboard_metrics.py), [analytics](analytics.py) |
| Immutable question revisions, validated imports, and feedback | [Question quality](question_quality.py), [importer](importer.py) |
| Persistence, accounts, and hosted checkout | [SQLite layer](db.py), [authentication](auth.py), [Stripe adapter](stripe_payments.py) |

## Test and content boundaries

```sh
.venv/bin/python -m pip install playwright
.venv/bin/python -m playwright install chromium
.venv/bin/python scripts/make_fixture.py  # once per checkout; refuses to overwrite
.venv/bin/python -m pytest tests/ -q
.venv/bin/python scripts/check_public_tree.py  # use --staged for a staged first snapshot
```

On Linux, Playwright may also need [browser system dependencies](https://playwright.dev/python/docs/browsers#install-system-dependencies). The [checks workflow](.github/workflows/ci.yml) runs tests using generated fixtures and rejects private content paths and common sensitive file types across Git history. The check is a guardrail, not a substitute for reviewing new screenshots and other assets before publication.

This is a **source showcase**, not the production deployment or exam material. It contains no production question bank, source PDFs, customer database, or private deployment scripts. All example content is fictional; the test JSON is generated locally and ignored by Git. Third-party notices are retained under [vendored PDF.js](static/vendor/pdfjs/README.md). Public viewing does not grant an open-source license to the ClickCert application.
