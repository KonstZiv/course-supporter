---
title: Assignments
language: en
role: authors
keywords:
  - authors
  - assignment
  - assignment type
  - project
  - starter archive
  - list of criteria
  - methodological guide
last_updated: 2027-01-01
---

# Assignments

An assignment on the Course Supporter platform is an ordinary material that you gave a type in the "Document type (Тип документа)" window. The type determines what the student submits and who reviews it: a test is checked by the system itself, and all other work is reviewed by the Mentor — the platform's program.

In tooltips, the app sometimes says "kind of assignment" («вид завдання») — it is the same as the assignment type.

## Assignment types {#types}

| Type in the window | What the student submits | Who reviews it |
|---|---|---|
| "Not an assignment (Не завдання)" | nothing: it is an ordinary material | — |
| "Test (Тест)" | answers to questions right in the portal | the system, against your marks of the correct answers |
| "Short assignment (Коротке завдання)" | one file | the Mentor |
| "Assignment (Завдання)" | one file | the Mentor |
| "Project (Проєкт)" | an archive with a whole project, up to 100 MB | the Mentor |

<!-- frame 15: the "Document type (Тип документа)" window — "Educational (Навчальний)" and "Assignment (Завдання)" chosen; all types with tooltips are visible -->

Next to the types in the window there are tooltips about the amount of work — "5–10 хв, quiz" (5–10 min, quiz), "20–60 хв" (20–60 min), "мульти-крок" (multi-step), "1–2 тижні" (1–2 weeks). They appear only when you hover over the button, and they say nothing about what the student submits or who reviews it — hence the table above.

The student submits a "Short assignment" and an "Assignment" in the same way: one file. A submitted piece of work is up to 10 MB; a single file with plain text or code is no more than 1 MB. The only difference is how detailed the list of criteria the Mentor uses to review the work is: for a short assignment — a few main requirements, for an assignment — also the completeness and quality of the solution. Choose "Short assignment" for a small exercise, and "Assignment" for multi-step work.

## Worth knowing before uploading {#before-upload}

- **The type is chosen once.** After uploading, the app does not show it and does not let you change it. You can tell only two types: a project has a line about the starter archive below it, and a test has an "Open the test (Відкрити тест)" button. This matters: a material that got an assignment type by mistake becomes, for the student, an assignment with a work submission form. If you made a mistake, delete the material and upload it again with the right type (units will be charged again for the new processing — see [Who pays for processing](materials.md#cost)), or write to the Course Supporter platform administrator ([how to contact them](../index.md#authors)): they can change the type without processing it again. The type of a test cannot be changed: a test can only be hidden. This is how the platform works as of October 2026.
- **Each file is a separate assignment.** The basic and advanced levels are two files and two assignments.
- **An assignment has to be an educational material.** The student will not see an assignment with the "Methodological (Методичний)" role. About roles — [Materials](materials.md#role).
- **The assignment text is the content of the file itself.** There is no separate field for the brief, so the file must say what exactly to submit and in what form.
- **A test from a file is accepted only in YAML format.** For any other file with the "Test" type, the app says: "A test is uploaded only as a YAML file (.yaml or .yml). Choose another kind of assignment or upload a YAML file." («Тест завантажується лише файлом YAML (.yaml чи .yml). Оберіть інший вид завдання або завантажте файл YAML.») It is simpler to create a test with the "New test (Новий тест)" button — see [Tests](tests.md).
- **When the student can submit work.** When the assignment is in the "Ready (Готово)" state and its criteria have been composed ([The assignment's list of criteria](#criteria)). A test needs no criteria, but it has to be published. In a project with a starter archive, at least one version of the archive has to be ready as well.

## How your requirements reach the Mentor {#requirements}

Write everything the student has to do in the assignment text: both the student and the Mentor read it. Put your advice to the Mentor — what matters most, what is acceptable, what has not been taught yet — in the section's guide. The guide explains the assignment's requirements but adds no new ones: what is not in the assignment, the Mentor will not require.

1. Put the guide in the same section as the assignment, with the "Methodological" role. It has to be a text — md, txt, docx, html — or a web page: the Mentor does not read PDFs, presentations, video, audio or code.
2. Wait until it is in the "Ready (Готово)" state.
3. Run the Methodist ([Section descriptions: the Methodist](methodist.md)) and review the section description. When the Mentor puts together the criteria, it reads the fields "Description (Опис)", "Learning objectives (Навчальні цілі)", "Success criteria (Критерії успіху)" and "Common mistakes (Типові помилки)" and the core concepts of the section and the course. As of January 2027, it does not read the "Assessment approach (Підхід до оцінювання)" field.
4. Only then compose the criteria and invite students or submit work yourself on behalf of a test student.

The overall picture — who reads what — is shown on the page [How the platform understands your course](how-it-works.md#who-reads).

The guide and the description are shared by all assignments of a section — for example, basic and advanced level. So in the guide, say which assignment a piece of advice is about: the Mentor will take only what concerns the work it is reviewing. In the description, the Methodist marks the assignments — after it, check that the points are assigned to the right one. There is no separate field for a note on one assignment in the app. What to write in the guide and what not to do — in the subsection [Methodological material: your advice to the Mentor](materials.md#methodical).

## The project and the starter archive {#project}

A project is an assignment in which the student submits an archive with a whole project. You can attach a **starter archive** to a project — the starting project the student begins work from. Then the Mentor sees what exactly the student changed and added. A project without a starter archive is also possible — then all of the student's work counts as new.

A project review is paid for in units, just like reviews of other work: from the student's package, or from yours if you pay for this student's reviews ([Costs and history](costs-history.md)).

In the section panel, below the project row, there is "No starter archive is attached." («Базовий архів не прикріплено.») and the "Attach a starter archive (Прикріпити базовий архів)" button. A `.zip`, `.tar.gz`, `.tgz` or `.gz` archive of up to 100 MB will do.

<!-- frame 16: a project in the section panel — "Starter archive, version 1 (Базовий архів, версія 1)", state "Ready (Готово)", buttons "Manifest (Маніфест)" and "Upload again (Повторно)" -->

After uploading, a state appears next to it: "Preparing… (Нормалізація…)", then "Ready" or "Error (Помилка)". The "Manifest (Маніфест)" button shows which files went into the base and which were excluded and why — in the "Included (Включено)" and "Excluded (Виключено)" groups. The "Upload again (Повторно)" button uploads a new version of the archive.

<!-- frame 17: the "Manifest (Маніфест)" window of a starter archive — groups "Included (Включено)" and "Excluded (Виключено)" -->

A new version does not cancel the previous ones: work that students have already submitted stays tied to its version, and the student will see that the base has been updated. Students always get the latest ready version.

Important: if a starter archive is attached but none of its versions is in the "Ready" state yet — preparation is still going on or an error occurred — students will not be able to submit the project. Upload a version that processes successfully.

If the starter archive could not be prepared, the app shows the cause as a technical line in English — as of October 2026, this is how it is. Check that it really is a `.zip`, `.tar.gz`, `.tgz` or `.gz` archive, that it is not damaged and that it is no larger than 200 MB unpacked; create the archive again and press "Upload again". If that does not help, send this line to the platform administrator. An archive larger than 100 MB is rejected by the app straight away: "The archive is too large — the limit is 100 MB." («Архів завеликий — ліміт 100 МБ.»)

## The assignment's list of criteria {#criteria}

The Mentor reviews work on an assignment against a list of criteria. The platform puts the list together itself — from the assignment text, the section's guide, its description and the core concepts of the section and the course.

You are the one who starts it. For one assignment, open the "Criteria (Критерії)" screen and press "Compose criteria (Скласти критерії)". For several at once, open a section or the whole course and press "Compose for all (Скласти для всіх)". The price is on the button, and you are never charged more than that. Composing usually takes 2–3 minutes per assignment, and you can close the page. After that, all work on this assignment, from all students, is reviewed against the same list.

Until there is a list, students cannot submit work: they see the assignment, but not the submission form. So please compose the list as soon as the assignment is ready.

Important: a composed list does not change by itself, and a change to the section description or the guide does not reach it. So get them right first, and only then compose the list. If the description or the guide has changed since, you can compose the list again or correct it yourself; otherwise the Mentor will take the new guide into account only in the text of the reviews that follow. Which fields of the description it reads — on the page [How the platform understands your course](how-it-works.md#summary).

If you change the assignment itself — its text or type — the criteria have to be updated: press "Compose again (Скласти заново)", or, if the change to the text is small, "Keep the same (Лишити ті самі)" — that is free. Until then the assignment takes no new work. Work students have already submitted is not lost: it will be reviewed as soon as the criteria appear.

You can view and edit the list in the author app: in the node panel, next to the assignment, press "Criteria (Критерії)". It shows the system’s list or yours, the pass rule and what the system noticed in the assignment; "Edit the list (Правити перелік)" opens editing, and "Return to the system’s list (Повернути перелік системи)" cancels your edit. The same can be done with API requests — on the page [Tests and criteria via the API](api.md).

**Where it shows.** Every criterion without mandatory points and every mandatory point has the mark "Where it shows (Де видно виконання)": "In one place of the work (В одному місці роботи)" or "Across the whole work (У всій роботі)". The first means that being met shows in one place — in one function or paragraph, for example. The second means that checking it needs the whole work: how many of something there are, whether it is in every place, whether something is absent, whether two places agree. The system suggests the mark, and you can correct it while editing the list. If you set "In one place of the work" on a text whose wording usually concerns the whole work (words such as "every", "all", "at least", "without"), the editor warns you and asks whether to keep your mark; the decision stays yours. The mark matters for later attempts: a point marked "In one place of the work" is reviewed again only when the place of the work it refers to has changed, while a point marked "Across the whole work", or with no mark, is reviewed again as soon as the student changes any part of the work.

## What the Mentor does with a piece of work {#review}

As of January 2027, this is how work of the "Short assignment", "Assignment" and "Project" types is reviewed. More on review — on the page [How the platform understands your course](how-it-works.md#summary).

First, the platform runs a security check on the work, and on the first submission it also checks whether the work looks like an attempt at this particular assignment. Then the Mentor assesses the work against each criterion of the list separately.

For each criterion that is not met, the review gives a comment in three parts: how it is done now, what the problem is, how it should be. If several unmet criteria have one and the same cause, the review gives one full remark, and the rest refer to it briefly. In addition, up to three links to places in your course where this topic is explained can be added to a criterion: a time in a video or audio (minutes and seconds), a slide, a paragraph or a file. The platform picks the links by the criterion's core concepts, so a criterion whose concepts did not match the course's concepts will have no links. Only educational materials in the "Ready" state go into the links; assignments, tests and service files do not.

**Whether the work is passed.** Each criterion in the list has a weight: a major criterion weighs 3, a moderate one 2, a minor one 1. The work's score is the share of the weights of the criteria met, as a percentage, rounded down. A minor criterion is a plus, not a requirement: when met, it adds to the score; when not met, it does not lower the score and gives no remark in the review. So work in which all major and moderate criteria are met gets 100. Usually the work is passed when the score is at least 80. The review tells the student the score, the pass mark and the rule by which the decision was made.

A criterion is mandatory for passing only if you marked it as mandatory yourself. The weight "major" suggested by the automatic check affects only the score until you mark the criterion mandatory for passing: such a criterion is assessed, shown in the review and counts in the score, but does not block passing by itself — even when you saved the list, having only corrected something else in it. If your list has at least one criterion that you marked as mandatory yourself, the work is passed when every such criterion is met and the score is at least 70. A criterion can be marked on the "Criteria (Критерії)" screen: while editing, use the switch "Mandatory for passing (Обов'язковий для заліку)" next to a criterion with the weight "major (головний)"; or with API requests — details on the page [Tests and criteria via the API](api.md#criteria-pass).

If a student submits the same work again for the same assignment, and the assignment, the list of criteria and the Mentor itself have not changed in the meantime, they get the review of their previous attempt — the platform does not review it again; the review starts with a note that the work has not changed. Units are not charged for such a repeated submission. The copy is given only in the same language: if the student asks for the review in another language, the same work is reviewed again, as a new one. The same work is also reviewed again if the student wrote to the Mentor about it under the previous review and has not had an answer yet. If you changed only the guide, the student gets the same review for the same work. When we update the Mentor (change its instructions, model or review rules), the same work is reviewed again, and the result may differ from the previous one. To see a new review on behalf of a test student, change the work.

Next — [Tests](tests.md).
