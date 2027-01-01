---
title: API
language: en
role: api
keywords:
  - api
  - swagger
  - integration
  - test
  - webhook
  - replies
last_updated: 2026-12-31
---

# API

The machine-readable specification of all routes is in the API description: [api.pythoncourse.me/openapi.json](https://api.pythoncourse.me/openapi.json).
Below is a guide for a school platform that submits students' work through the API: how to accept
answers to a test, which file names are accepted, what is checked in a student's comment, and how to
accept a student's replies to a review.

## A test as a submission {#tests}

A test is submitted not as a file but as answers to its questions. Both routes below take the school's
access key in the `X-API-Key` header with the `CHECK` scope — the same as for submitting a file. A key
without this scope gets **403** `Requires scope: check`.

A test is checked against the correct answers the author marked in the test itself (see
[For authors](../authors/tests.md#test)), and the routes below see only the version the author has
published; the review arrives by webhook, just as for a file.

### Read the test {#test-structure}

```bash
curl https://api.pythoncourse.me/api/v1/homework/tasks/$TASK_ID/test \
     -H "X-API-Key: $CHECK_KEY"
```

Response **200** — exactly three fields:

```json
{
  "version": "3f9c1e…",
  "accepting_answers": true,
  "questions": [
    {
      "number": "1",
      "text": "Що таке контекстне вікно моделі?",
      "options": [
        {"label": "а", "text": "Вікно редактора, у якому агент показує зміни"},
        {"label": "б", "text": "Обсяг тексту, який модель бачить за один виклик"}
      ]
    }
  ]
}
```

- **`version`** — the current version of the test. Send it back as `test_version` together with the
  answers.
- **`accepting_answers`** — whether answers are accepted right now. While it is `false`, a submission
  is refused with the code [`TEST_FORM_UNAVAILABLE`](#TEST_FORM_UNAVAILABLE) — show the student the
  test, but do not accept answers.
- **`questions`** — the questions and options of the published version: the number and text of each
  question, the label and text of each option. Texts are as the author wrote them; the system sets
  the numbers and labels in order — Ukrainian letters for a course in Ukrainian, lowercase Latin
  letters for the rest.

There is nothing from the key here: no correct options, no information on how many there are in a
question, no explanations. The author indicates questions with several correct answers in words in
the question text, so show a checkbox next to each option.

**404** `Task not found.` — the same response for an assignment that does not exist, a deleted one,
another school's assignment and an assignment that is not a published test: another material, or a
test the author has not published yet.

### Send the answers {#submit-test}

```bash
curl -X POST https://api.pythoncourse.me/api/v1/homework/submit-test \
     -H "X-API-Key: $CHECK_KEY" -H "Content-Type: application/json" \
     -d '{
           "student_external_id": "student-42",
           "course_node_id": "…",
           "node_id": "…",
           "authored_document_id": "…",
           "answers": {"1": ["б"], "2": ["а", "в"]},
           "test_version": "3f9c1e…",
           "response_language": "en"
         }'
```

| field | required | what it is |
|---|---|---|
| `student_external_id` | yes | the student's identifier in your system |
| `course_node_id` | yes | the course |
| `node_id` | yes | the course node the test belongs to |
| `authored_document_id` | yes | the test itself |
| `answers` | yes | question number → labels of the marked options |
| `test_version` | no | the `version` returned by reading the test |
| `webhook_url` | no | the webhook address for this submission; without it — the school's default address |
| `response_language` | no | the review language, an ISO 639-1 or 639-3 code |
| `student_note` | no | the student's comment on the attempt, up to 2,000 characters (see [A student's comment](#student-note)) |

**Answers.** Send each label exactly as the structure route showed it (`label`) — with the same
letters and in the same case. A question without an answer is not refused — it counts as wrong. A
question or label that the test does not have is refused with
[`ANSWERS_DO_NOT_MATCH_TEST`](#ANSWERS_DO_NOT_MATCH_TEST).

**Test version.** `test_version` is optional. If it is sent and is not the current one, the refusal is
[`TEST_VERSION_CHANGED`](#TEST_VERSION_CHANGED): the test changed while the student was answering.
Without it, the answers are matched against the current version.

**202** — the submission is accepted:

```json
{"submission_id": "…", "student_id": "…", "status": "received", "job_id": "…", "duplicate": false}
```

The same answers sent twice are two attempts: each is checked and gets its own review.

The course, node and assignment are checked the same way as when submitting a file: **404** for
whatever your school does not have — and the same **404** `Task not found.` for an assignment that is
not a published test. Then come the test's own checks, each with its own code (see
[Refusals of a test submission](#test-refusals)).

A file sent to a test assignment by the file submission route (`POST /api/v1/homework/submit`) is
refused with the code [`TEST_ANSWERS_REQUIRED`](#TEST_ANSWERS_REQUIRED), and one sent to a test the
author has not published yet gets **404** `Task not found.`, as for a missing assignment.

### The review in the webhook {#webhook}

The review of a test is delivered by the `reviewed` event — the same as for a file, with the same
fields. For a test, they mean the following:

| field | for a test |
|---|---|
| `review.score` | the share of correct answers, a whole number of per cent, rounded down |
| `review.passed` | whether the pass mark is reached; if the author did not set a pass mark — `true`: there is no bar that can be missed |
| `review.correctness` | from the score: `100` → `correct`, `0` → `incorrect`, otherwise → `partially_correct` |
| `review.review_text` | the review as text (Markdown) — you can show it to the student as it is |
| `structure.test` | the same by question: `number`, `correct`, `correct_answer` (the label and text of the correct options), `explanation`; and also `score`, `explanations_in_course_language`, `retry_offer` |

If the review could not be put together, a `failed` event arrives with the reason in `reason`:

#### `path_failed` {#path_failed}

The submission could not be reviewed because of a failure on our side, and there will be no review of
it. Offer the student to send the answers again.

#### `test_not_ready` {#test_not_ready}

**Does not arrive for tests created in the system**: a submission is checked against the version of
the test it was accepted for, and a published version always has correct answers. Previously, this
reason meant that, while the submission was waiting to be checked, the author removed or changed the
answer key. If your platform already handles it, you can keep the handling: tell the student the test
is temporarily not accepting answers, and offer to try later.

## Refusals of a test submission {#test-refusals}

A refusal arrives before anything is saved: no submission is created, nothing is recorded. The
`detail` field has the reason code and an explanation, `{"code": "…", "details": "…"}`. The code is
for your code; pick the words for the student yourself by the code, and `details` is a fallback text
for a code your platform does not know yet.

The checks go in this order: whether the test accepts answers at all → whether it is the right version
→ whether the questions and labels match → the student's comment (see [A student's comment](#student-note)).
So a submission with several defects gets the code of the first one.

#### `TEST_ANSWERS_REQUIRED` {#TEST_ANSWERS_REQUIRED}

**422.** A file was sent to a test. A test is taken with answers: send them by the
[`POST /api/v1/homework/submit-test`](#submit-test) route.

#### `TEST_FORM_UNAVAILABLE` {#TEST_FORM_UNAVAILABLE}

**409.** Tests are temporarily not accepting answers. A test created in the system cannot be taken as a
file either, so tell the student the test is temporarily unavailable, and try later — when reading the
test shows `accepting_answers: true` again.

#### `NOT_A_TEST_TASK` {#NOT_A_TEST_TASK}

**422.** **Not issued for tests created in the system**: for an assignment that is not a published
test, the test routes respond **404** `Task not found.`. Previously, this code meant the assignment was
not a test. If your platform already handles it, you can keep the handling: send the work as a file or
check that it is really the test assignment that is specified.

#### `TEST_VERSION_CHANGED` {#TEST_VERSION_CHANGED}

**409.** The answers were given to a version of the test that is no longer current: the author changed
the test while the student was answering. Read the test again, show the student the new version and
send the answers to it.

#### `TEST_NOT_READY` {#TEST_NOT_READY}

**409.** **Not issued for tests created in the system**: a published version of a test always has
correct answers, and the routes do not see an unpublished test at all. Previously, this code meant
there was no answer key for the current version of the test. If your platform already handles it, you
can keep the handling: tell the student the test is not ready yet, and try later.

#### `ANSWERS_DO_NOT_MATCH_TEST` {#ANSWERS_DO_NOT_MATCH_TEST}

**422.** The answers name a question or option that the test does not have; `details` lists them.
Compare the answers with the reading of the test — question numbers and option labels — and send them
again.

## The file name {#file-name}

In a file submission (`POST /api/v1/homework/submit`), send **file names in UTF-8**. A name in another
encoding cannot be recognised: it is read distorted, or the submission is refused. The name is checked
before anything is saved; letters of any alphabet, spaces and emoji are allowed. Zero-width invisible
spaces do not get a name refused: they are only flagged.

#### `suspicious_file_name` {#suspicious_file_name}

**422.** The name of the file was refused, not its content; `details` gives the reason: the name is not
in UTF-8, or it has hidden, control or text direction characters. Ask the student to rename the file
and send it again. If a file inside an archive has such a name, the submission is accepted, and the
check refuses it later and names that file: it is the one to rename, not the archive.

## An assignment without criteria {#criteria-not-ready}

The Mentor reviews work on a short assignment, an assignment or a project against criteria, and the
author of the assignment has them composed. While there are none, or the author has just changed the
assignment's text, a file submission (`POST /api/v1/homework/submit`) is refused. Nothing from the
refused submission is saved, and nothing is charged.

#### `criteria_not_ready` {#criteria_not_ready}

**409** `{"code": "criteria_not_ready", "details": {}}`. The assignment takes no work for now. Tell
the student that they can submit the work a little later, and the author that the assignment's
criteria have to be composed (see [Put the list together](../authors/api.md#criteria-compose)). Then
send the work again.

## A student's comment {#student-note}

To a file submission (`POST /api/v1/homework/submit`, the `student_note` form field) and to answers to
a test (`POST /api/v1/homework/submit-test`, the `student_note` field), the student can add a comment —
a question or a clarification about the work. The comment is checked before anything is saved:

- **length** — up to 2,000 characters; a line break counts as one character, spaces at the beginning
  and end are not counted and not saved;
- **text checks** — the same as for text files of a submission. Only characters that never occur in
  legitimate text cause a refusal: text direction changes, tag and control characters. Zero-width
  invisible spaces and phrases resembling instructions to the review system do not get a comment
  rejected: they are flagged and assessed separately by the model-based security check of the
  submission.

A comment that did not pass is refused together with the submission: nothing is saved — no
submission, no file, no answers. Show the student the reason, let them fix the comment and send the
submission again. A submission without a comment is not affected by these checks. In a file
submission, the comment is checked last, after the file and the assignment; in a test submission —
after the answers.

#### `STUDENT_NOTE_TOO_LONG` {#STUDENT_NOTE_TOO_LONG}

**422.** The comment is longer than 2,000 characters; `details` gives its length. Ask the student to
shorten the comment.

#### `STUDENT_NOTE_REJECTED` {#STUDENT_NOTE_REJECTED}

**422.** The comment did not pass the text check. `details` starts with the check category and a
colon:

| category | what is in the comment |
|---|---|
| `suspicious_unicode` | text direction characters, tag or control characters; they often come with text copied from another program |
| `charset_violation` | a string that is not valid Unicode — for example, a lone surrogate `\ud800` in JSON |

Ask the student to rewrite the comment without this.

## The price of a review in the portal {#review-price}

A student who pays for their own review sees its price before submitting:
**`POST /api/v1/portal/tasks/{authored_document_id}/estimate`** with the portal session and the same
file in the `file` field answers with the price `price_units` and the available units
`available_units`. The submission —
**`POST /api/v1/portal/tasks/{authored_document_id}/submissions`** — takes this price in an optional
form field `shown_price_units`: a whole number of units, 0 or more.

At the moment of submission the price is counted again. If it is not above the one sent, the work is
accepted, and its review is charged no more than the price counted at that moment — whenever the
review starts and whatever it costs. Without the field the work is accepted at the price of that
moment, with the same limit. The field has no effect when the course author pays for the review, or
for a test. A submission with the school's key (`POST /api/v1/homework/submit`) takes no price.

The refusals below have a `detail` field of the form `{"code": "…", "details": {…}}`, where `details`
is an object with numbers. Nothing from a refused submission is saved. The units are checked first,
then the price.

#### `insufficient_units` {#insufficient_units}

**402.** The available units do not cover the review. `details` has `price_units` (the price),
`available_units` (available) and `missing_units` (how many are missing). Offer the student to buy a
package.

#### `price_changed` {#price_changed}

**409.** The price has grown since it was shown to the student: for example, the author added to the
guide of the section, or the model's peak hour came. `details` has `price_units` (the price now),
`shown_price_units` (the one sent) and `available_units` (available). Show the new price; if the
student agrees, send the same work again with the new number in `shown_price_units`.

## A student's replies {#replies}

Replies are taken on reviews of assignments, except projects and tests. For a review of a project or
a test, the routes below respond as if there were no replies: sending — **404** `Submission not found.`,
reading — an empty list of threads and `accepting_replies: false`.

A student can reply to a comment in their review — with a question, an objection or a comment — and the
next review of their work will answer every reply. Only the work changes the grade: a reply does not
change the verdict by itself, whatever it says. Both routes take the school's key in the `X-API-Key`
header with the `CHECK` scope — the same as for a submission.

### Send a reply {#reply-post}

```bash
curl -X POST https://api.pythoncourse.me/api/v1/feedback/submissions/$SUBMISSION_ID/comments \
     -H "X-API-Key: $CHECK_KEY" -H "Content-Type: application/json" \
     -d '{
           "student_external_id": "student-42",
           "item_id": "c3",
           "kind": "question",
           "body": "Чому критерій 3 не виконано? Перевірка порожнього списку є в рядку 12.",
           "parent_id": null
         }'
```

| field | required | what it is |
|---|---|---|
| `student_external_id` | yes | the student's identifier in your system; this route does not create a student |
| `item_id` | yes | the review comment: `c3` — a criterion, `c3.p2` — one of its points |
| `kind` | no | `question` — a question, `objection` — an objection, `comment` — a comment; without it the reply is saved as `comment`. During the next review the Mentor determines the kind itself and may change the one you sent too |
| `body` | yes | the text of the reply, up to 2,000 characters |
| `parent_id` | no | the comment in the same thread this is an answer to; without it — an answer to the review comment itself |

**201** — the reply is saved:

```json
{
  "id": "…",
  "submission_id": "…",
  "item_id": "c3",
  "parent_id": null,
  "author": "student",
  "kind": "question",
  "body": "Чому критерій 3 не виконано? Перевірка порожнього списку є в рядку 12.",
  "created_at": "2026-11-16T10:00:00Z",
  "answered_in_submission_id": null
}
```

`answered_in_submission_id` — the submission whose review answered the reply; while none has answered
it — `null`.

**Which review can be replied to.** A reply is answered by the student's next submission for this
assignment, so it is accepted only by the latest reviewed attempt: the review is written; no later
submission by the student for this assignment has been reviewed or is being reviewed (a later one that
was rejected or could not be reviewed does not get in the way); the review concerns the current
version of the assignment. Otherwise — the refusal [`not_latest_review`](#not_latest_review).

**Limit.** Up to 5 student replies per comment between two submissions. A new submission opens a new
limit — for the comments of its review.

**The text** is checked the same way as [a student's comment](#student-note) on a submission: line
breaks count as one character, spaces at the beginning and end are not counted and not saved; text
direction, tag and control characters cause a refusal. Phrases resembling instructions to the review
system do not get a reply rejected: they are assessed separately by the security check, and the review
answers such a reply without its text.

### Read the threads {#reply-get}

```bash
curl "https://api.pythoncourse.me/api/v1/feedback/submissions/$SUBMISSION_ID/comments?student_external_id=student-42" \
     -H "X-API-Key: $CHECK_KEY"
```

**200** — the comment threads of this review:

```json
{
  "accepting_replies": true,
  "threads": [
    {"item_id": "c3", "comments": [{"id": "…", "author": "student", "kind": "question", "…": "…"}]}
  ]
}
```

**`accepting_replies`** — whether this review will accept a reply right now (the assignment accepts
replies, and this is the student's latest reviewed attempt on the current version of the assignment):
while it is `false`, do not offer the student to write a reply — sending will be refused.

A comment's thread runs through all the student's attempts on the same version of the assignment:
their reply to one review, the answer in the next one, their answer to the answer. Comments are in
time order, nesting is via `parent_id`; the author is `student` or `mentor`. A review comment without
a single reply has no thread.

### Refusals of replies {#reply-refusals}

**404** `Submission not found.` — the same response for a submission that does not exist, a submission
of another student or another school, a deleted submission, an unknown `student_external_id` — and for
an assignment that does not accept replies (a project or a test). Reading the threads of such an
assignment gives an empty list and `accepting_replies: false`.

Next — **422** with the `detail` field in the form `{"code": "…", "details": {…}}`. Unlike other
refusals, `details` here is an object: empty or with the refusal's parameters. The checks go in this
order: where the reply goes — [`not_latest_review`](#not_latest_review) →
[`unknown_item`](#unknown_item) → [`parent_not_in_thread`](#parent_not_in_thread) →
[`comment_limit_reached`](#comment_limit_reached); then the text —
[`comment_empty`](#comment_empty) → [`comment_too_long`](#comment_too_long) →
[`comment_rejected`](#comment_rejected). So a reply with several defects gets the code of the first
one.

#### `not_latest_review` {#not_latest_review}

**422.** This review is no longer the one the next submission will answer: there is a later
submission that has been reviewed or is being reviewed, the review is not written yet, or the
assignment has changed since it. Show the student the latest review — a reply can be written to it.

#### `unknown_item` {#unknown_item}

**422.** The review has no comment with this `item_id`. Check the comment's identifier.

#### `parent_not_in_thread` {#parent_not_in_thread}

**422.** `parent_id` does not name a comment from this review comment's thread. Read the threads again
and answer a comment from them — or send the reply without `parent_id`.

#### `comment_limit_reached` {#comment_limit_reached}

**422.** There are already 5 student replies to this comment; `details.max` is `5`. Further replies
can be written to the review of the next submission.

#### `comment_empty` {#comment_empty}

**422.** The reply is empty or consists only of spaces.

#### `comment_too_long` {#comment_too_long}

**422.** The reply is longer than 2,000 characters; `details.max` is `2000`. Ask the student to shorten
it.

#### `comment_rejected` {#comment_rejected}

**422.** The reply did not pass the text check; `details.category` is the category:
`suspicious_unicode` (text direction characters, tag or control characters) or
`charset_violation` (a string that is not valid Unicode). Ask the student to rewrite the reply without
them.

## Open courses: enrollment by a link {#open-courses}

An author can let students enroll in a course by themselves: the author opens the course's link and
gives it out; a student who follows it signs up, confirms the email, and only then gets the course.
The student pays for the reviews, as before. All refusals of these routes carry `detail` in the form
`{"code": "…", "details": "…"}` and never repeat what was sent: no email, login, token or password.

### The author's link {#enrollment-link}

The routes take the school's access key in `X-API-Key` with the `PREP` scope and act on the author's
own course — a root node. Another author's course, a section (not a root) or an unknown id is
**404** `Course not found.`

| Route | What it does |
|---|---|
| `GET /api/v1/nodes/{course_id}/enrollment-link` | The link and whether it is open. |
| `POST /api/v1/nodes/{course_id}/enrollment-link/open` | Gives the course a key if it has none; again — nothing changes. |
| `POST /api/v1/nodes/{course_id}/enrollment-link/rotate` | A new key: the old link stops working at once. |
| `POST /api/v1/nodes/{course_id}/enrollment-link/close` | No key: the link stops working. |

Each answers **200** `{"open": true, "key": "…", "url": "https://campus…/{tenant_id}/join/{key}"}`
(`key` and `url` are `null` while closed). Students already enrolled keep the course whatever
happens to the link. In `GET /api/v1/students` and `GET /api/v1/students/{student_id}/enrollments`
each row has `source`: `author` — the author enrolled the student, `self` — the student enrolled by
the link (for the roster: the source of the student's first enrollment).

### Enrollment by the link {#join}

These routes need no login.

1. **`GET /api/v1/portal/join/{tenant_id}/{key}`** — the course the link leads to: **200**
   `{"course_id", "course_title", "author_name", "languages"}`. A closed or unknown key, a deleted
   course or an inactive author — one answer, **404** [`course_not_found`](#course_not_found).
2. **`POST /api/v1/portal/join/{tenant_id}/{key}/signup`** with
   `{"login", "password", "email", "display_name"?, "interface_language"?, "adult": true,
   "terms_version", "text_sha256"}` — **202** `{"signup_id", "email_masked", "expires_at"}` and an
   email with the confirm link `{portal}/{tenant_id}/join/confirm?token=…`, in the language of
   `interface_language` (`en`/`eng` — English, otherwise Ukrainian). Nothing else is created yet: the
   student is not in the author's roster and not in billing until the email is confirmed. The
   request is void after 7 days. The same email may already be on other logins of this author (a
   family, a shared mailbox) — the answer is the same either way. Refusals: `adult` not `true`, a
   password shorter than 10 characters or an unknown language — **422**; another terms revision —
   **409** `terms_changed`; the login is taken in this author's portal (by a login or by a pending
   request) — **409** [`login_taken`](#login_taken).
3. **`POST /api/v1/portal/join/resend`** with `{"signup_id"}` — **202**, a new link; the previous one
   stops working, the 7 days are not extended. A confirmed or expired request — **404**
   [`signup_not_found`](#signup_not_found).
4. **`POST /api/v1/portal/join/confirm`** with `{"token"}` — creates at once the student, the login
   with this email confirmed, the enrollment (`source: self`), the "18 or older" mark and the consent
   to the terms, and answers **200** as `POST /api/v1/portal/login` does (`access_token`, …) plus
   `tenant_id` and `course_id`. The course is enrolled even if its link was closed since the signup.
   The same token again, or an expired one — **404** [`signup_not_found`](#signup_not_found). If
   someone took the login since the signup — **409** [`login_taken`](#login_taken) with
   `detail.signup_id`: the request stays; send **`POST /api/v1/portal/join/{signup_id}/login`** with
   `{"login", "token"}` (the same token; **204**) and confirm again.

### A student with a login joins a course {#courses-join}

**`POST /api/v1/portal/courses/join`** with the portal session (`Authorization: Bearer …`) and
`{"tenant_id", "key", "adult": true, "terms_version", "text_sha256"}` — one step: **201**
`{"status": "enrolled", "course_id"}`, or **200** `{"status": "already_enrolled", "course_id"}`. The
"18 or older" mark and the consent are recorded if missing. The student needs a confirmed email —
otherwise **409** [`email_confirmation_required`](#email_confirmation_required) (add one with
[`POST /api/v1/portal/recovery-email`](#recovery-email)). A link of another author is **404**
[`course_not_found`](#course_not_found): a session belongs to one author's portal.

### The student's recovery email {#recovery-email}

**`POST /api/v1/portal/recovery-email`** with the portal session and `{"email", "current_password"}`
— **200** `{"recovery_email", "recovery_email_confirmed"}`, and a confirm link goes to the address.

- An address other than the stored one (the first one too) needs `current_password`. Without it —
  **403** with `detail.code` `current_password_required`; a wrong one — **403**
  `current_password_wrong`. Too many attempts — **429** with `Retry-After`: they count together with
  the attempts of `POST /api/v1/portal/login`.
- After a change of the address all the student's sessions end, this one included: sign in again. A
  confirmed address that was replaced gets a notice.
- The stored address again only mails a new confirm link: no password is needed, the session goes on.

A portal session also ends when the student's password is changed (by a mailed link or by the author)
and when the author deactivates the login; the next request gets **401**. Links to reset the password
or confirm an address that were mailed before a change of the password or the address stop working.

### Login by email {#login-by-email}

**`POST /api/v1/portal/login-by-email`** with `{"email", "password"}` — for the shared login page. The
password is checked against every active login with this **confirmed** email:

- one match — **200** as `POST /api/v1/portal/login`, plus `tenant_id`;
- several (the same password at two authors, or two logins of one author with one mailbox) —
  **200** `{"choose": [{"tenant_id", "tenant_name", "login"}]}` with only the logins whose password
  matched, and no session; send the request again with the chosen `tenant_id` and `login` — the
  password is checked again for that login alone;
- none — **401** `Invalid login or password`, the same as `POST /api/v1/portal/login`, whether the
  email is unknown, not confirmed, the login deactivated or the password wrong.

`POST /api/v1/portal/login` itself is unchanged.

### Limits and codes {#open-courses-codes}

The public routes are limited per client address, per course key, per request, per email and per
student; the counts are shared by all server processes. Over a limit — **429**
[`rate_limited`](#rate_limited) with `Retry-After` (seconds); the numbers of the limits are not in the
answer. Signup and resend name the limit in `detail.limit`: `course` — requests by this link, `email` —
letters to this mailbox, `network` — requests from this network address; without the field — one letter a
minute per request.

#### `course_not_found` {#course_not_found}

**404.** No open course by this link.

#### `signup_not_found` {#signup_not_found}

**404.** No pending request: unknown, already confirmed or expired.

#### `login_taken` {#login_taken}

**409.** The login is taken in this author's portal; ask for another one.

#### `email_confirmation_required` {#email_confirmation_required}

**409.** Joining a course needs a confirmed email first.

#### `rate_limited` {#rate_limited}

**429.** Too many requests; try again after `Retry-After` seconds.
