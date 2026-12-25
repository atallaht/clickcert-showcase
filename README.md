# ClickCert

ClickCert helps people studying for the California LCSW Law & Ethics exam decide what to practice next. In the dashboard below, the learner got **28 of the last 30 answers right** but scored just **44.4% in section 1C** in the full practice sample. That’s where to start the next session.

**Python · Flask · SQLite · Jinja · JavaScript · pytest · Playwright**

**[Run locally](#run-locally) · [Code tour](#code-worth-a-look) · [Engineering walkthrough](docs/engineering.md) · [Score breakdown](docs/engineering.md#one-exam-two-percentages) · [Tests](#tests)**

![Dashboard showing four of five readiness checks met. Section 1C falls below the practice target despite strong recent accuracy.](docs/images/dashboard.png)

*The screenshots show the running app with a fictional learner, questions and scores. Readiness checks are study signals, not a prediction of passing the official exam.*

## Run locally

From the repository root with [uv](https://docs.astral.sh/uv/):

```sh
uv run --no-project --python 3.12 --with-requirements requirements.txt python run_demo.py
```

<details>
<summary>Use Python 3.12+ and pip instead</summary>

On macOS or Linux:

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python run_demo.py
```

On Windows:

```powershell
py -3.12 -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
.venv\Scripts\python.exe run_demo.py
```

</details>

Open [the local demo](http://127.0.0.1:8000/_showcase/start). It signs you in with a practice history and three completed mock exams. You don’t need an account or API keys. If port 8000 is busy, append `--port 8001` and open the address the terminal prints. Stop with `Ctrl+C` to discard the temporary database.

- In **Analytics**, scroll to “Why you scored the way you did.” The latest mock shows 59 correct and 72 answered. [See why the score is 59/75](docs/engineering.md#one-exam-two-percentages).
- In **Practice**, answer a question and expand **Show rationale** for immediate feedback.
- In **Mock Exam**, start a 75-question, 90-minute exam. Choose an answer, flag the question, move on and refresh. Find the flag in the navigator and revisit the saved answer. The timer keeps running.

| [Practice feedback](docs/images/practice.png) | [Timed mock exam in dark mode](docs/images/mock-exam.png) |
| --- | --- |
| ![A fictional workshop question with the rationale expanded](docs/images/practice.png) | ![Question 3 flagged for review beside the exam navigator and countdown](docs/images/mock-exam.png) |

## Code worth a look

| Question | Implementation | Evidence |
| --- | --- | --- |
| What if the learner clicks Submit while an answer is saving? | [Browser queue](static/mock.js#L118) and [submission transaction](app.py#L1261) | [Stalled request in Chromium](tests/test_mock_browser.py#L145) · [Concurrent writers](tests/test_attempt_lifecycle.py#L278) |
| Can an edit change how an earlier answer is graded? | [Signed practice references](app.py#L881) and [exam snapshots](app.py#L1158) | [Change the key while a question is open](tests/test_question_quality.py#L110) |
| How do skips affect a score? | [Section accuracy](analytics.py#L57) and [skip counts](dashboard_metrics.py#L402) | [Skips and small samples](tests/test_analytics_revamp.py#L234) |
| What if Stripe sends the same payment event twice? | [Checkout event handling](stripe_payments.py#L365) | [Duplicate delivery](tests/test_payments.py#L367) · [Delayed payment](tests/test_payments.py#L392) |

[Follow one answer from the browser to the final score →](docs/engineering.md)

## Tests

[GitHub Actions](https://github.com/atallaht/clickcert-showcase/actions/workflows/ci.yml) runs the [public content check and test suite](.github/workflows/ci.yml) on pushes to `main` and on pull requests. The [first public run](https://github.com/atallaht/clickcert-showcase/actions/runs/51428825616) passed 748 tests, including browser tests in Chromium.

From a full Git clone, use the pip environment above. These commands use macOS/Linux paths. On Windows, replace `.venv/bin/python` with `.venv\Scripts\python.exe`.

```sh
.venv/bin/python scripts/check_public_tree.py
.venv/bin/python -m pip install playwright
.venv/bin/python -m playwright install chromium
.venv/bin/python scripts/make_fixture.py  # once per checkout; refuses to overwrite
.venv/bin/python -m pytest tests/ -q
```

Linux may also need [Chromium system dependencies](https://playwright.dev/python/docs/browsers#install-system-dependencies).

## About this repository

This is a source showcase, not exam preparation material or a production deployment. The [local runner](run_demo.py#L82) uses fictional data and disables external provider configuration. The production question bank, source PDFs, customer database and private deployment scripts are excluded. Git ignores the generated test fixture.

Public viewing does not grant an open-source license to the ClickCert application. [PDF.js and bundled third-party notices](static/vendor/pdfjs/README.md).
