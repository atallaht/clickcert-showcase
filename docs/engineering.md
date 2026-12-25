# From the last click to the final score

[Back to ClickCert](../README.md) · [Run locally](../README.md#run-locally) · [Tests](../README.md#tests)

A learner changes an answer, jumps to the next question and clicks **Submit Exam**. The previous question is off screen. Its save request is still in flight. If the server grades first and a late save changes the answer afterward, the learner could review a choice that doesn’t match their score.

![The timed mock exam with one answer selected and question 3 flagged for review](images/mock-exam.png)

## Two requests, one result

[Flask](../app.py#L1184) loads the learner’s attempt. [Jinja](../templates/mock_take.html#L83) renders the questions and selections without sending the grading key to the page. JavaScript handles navigation and autosave. SQLite holds the attempt, so reloading the page doesn’t start a new clock.

1. **Capture the choice.** The [save queue](../static/mock.js#L118) records the question and choice at click time. If the learner changes their mind, the next save follows the first instead of racing it.
2. **Submit the whole form.** [Manual submission](../static/mock.js#L42) collects checked answers even on hidden cards and waits for the queue. [The Flask route](../app.py#L1261) reconciles those choices with stored answers. If a submitted selection is still missing, it [returns a conflict](../app.py#L1306) rather than silently grading a shorter exam.
3. **Check again inside the database transaction.** A browser queue can’t coordinate two server workers. [The write helper](../attempt_lifecycle.py#L40) uses SQLite’s `BEGIN IMMEDIATE` before [checking ownership and status](../attempt_lifecycle.py#L79). [Grading](../attempt_lifecycle.py#L153) records item results, completes the attempt and clears review flags in the same transaction.

The tradeoff is that SQLite admits one writer at a time. In exchange, the order of the writes has a clear meaning:

| Which transaction goes first? | Result |
| --- | --- |
| [Autosave](../attempt_lifecycle.py#L97) | The choice is available when submission reconciles the form and grades the exam. |
| Submission | The delayed save finds a completed attempt. [The route returns HTTP 409](../app.py#L1241) and leaves the graded answers alone. |

Two tests cover different failures. [Playwright stalls a request](../tests/test_mock_browser.py#L145), navigates away from the question, submits and checks the database after releasing the request. [A second test races two workers](../tests/test_attempt_lifecycle.py#L278) and checks that the saved selections and score agree whichever worker wins.

### When the timer runs out

Waiting for every save would let a stalled request hold the exam open. The [countdown](../static/mock.js#L32) triggers automatic submission without waiting for the queue or resending the manual form’s selections. Only answers saved in time for grading count. If the browser closes, the [server checks for expired attempts](../attempt_lifecycle.py#L227) on a subsequent authenticated request after a [30-second grace period](../attempt_lifecycle.py#L35). There’s no background timer that wakes up when the tab closes.

## What if a question changes?

A question ID alone can’t tell you which wording the learner saw. ClickCert handles that differently in each mode:

- **Mock exams** [save a snapshot at the start](../app.py#L1158). The grader uses that copy even if a newer version is available. The extra storage lets a completed exam keep its original context. A [rendering test](../tests/test_app.py#L596) checks that the snapshot and answer explanations stay out of the active exam page.
- **Practice** [signs a reference](../app.py#L881) to the learner, question, release and revision. When an answer arrives, the server verifies the reference and looks up that revision, subject to access checks. [This test](../tests/test_question_quality.py#L110) changes the answer key between page load and submission, then checks both the grade and the recorded revision.

## One exam, two percentages

![Fictional mock exam 3: 59 correct out of 75, with 72 answered and three skips in Ethics](images/analytics.png)

In this demo, the learner answered 72 questions and skipped three. The **mock score is 59/75 (78.7%)** because unanswered questions still count toward the exam total. The **Ethics accuracy is 26/39 (66.7%)** because that column asks how often the learner was correct when they chose an answer in that domain.

The [breakdown](../dashboard_metrics.py#L402) keeps skips separate from wrong choices. In this example, the learner missed 13 Ethics questions and skipped three. Counting all 16 as wrong answers would make it harder to distinguish a topic worth reviewing from a question the learner never attempted. [A regression test](../tests/test_analytics_revamp.py#L234) checks the full exam denominator and the “insufficient data” label for small samples.

The [dashboard](../dashboard_metrics.py#L219) also looks at recent practice, mock scores, coverage, weak sections and recency. These are study signals, not a prediction of passing the official exam.

## What the demo leaves out

[The runner](../run_demo.py#L82) clears provider settings before importing the app, creates a temporary SQLite database and offers a local sign-in shortcut. Keep it on loopback. The [Stripe integration](../stripe_payments.py#L365) is available to read, but the demo doesn’t take payments. [Tests with simulated events](../tests/test_payments.py#L367) distinguish a repeated notification from a new purchase and a completed checkout from a settled payment.

The [public content guard](../scripts/check_public_tree.py) scans reachable Git trees for prohibited paths, file types and sensitive patterns. It checks image signatures, not the text visible in screenshots. Review new images separately.
