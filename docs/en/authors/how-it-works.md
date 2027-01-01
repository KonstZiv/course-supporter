---
title: How the platform understands your course
language: en
role: authors
keywords:
  - authors
  - Methodist
  - Mentor
  - educational material
  - methodological material
  - section description
  - material processing
last_updated: 2027-01-01
---

# How the platform understands your course

The Course Supporter platform does not read your course the way a student does. It turns the materials into text and builds section descriptions from it. When the Mentor reviews work, it relies on these descriptions and on your guide. Once you know which assistant reads what and when, it becomes clear what to upload as an educational material and what as a methodological one, and why the guide and the section description are worth getting right before the criteria are composed.

## Who reads what {#who-reads}

Every material in a course has a role: **educational** or **methodological**. Educational materials are what the student studies: lectures, notes, presentations, assignments. Methodological materials are your advice to the platform's assistants: what to pay attention to, what is acceptable, what has not been taught yet. You choose the role when you upload — see [Materials](materials.md#role).

| | Educational material | Methodological material | Section description |
|---|---|---|---|
| Student | sees it | never sees it | does not see it |
| Methodist | reads it in brief: the title, a short summary, the concepts; assignments — in full | reads it in full | writes it |
| Mentor | reads only the assignment the work was submitted for: its title and text | reads it itself — a text or a web page from the section the assignment is in ([more](materials.md#methodical)) | reads four fields and the core concepts — [below](#summary) |

Two practical conclusions follow from this.

The Mentor reads the section's guide itself: when it puts together the assignment's criteria and when it writes each review. The Methodist is not needed for this — from the same guide it writes the section description. What to write so that the guide really helps — in the subsection [Methodological material: your advice to the Mentor](materials.md#methodical).

The student does not see a methodological material. The Mentor does not quote it or retell ready-made solutions from it, but it is a program and can make a mistake. So it is better not to put a ready-made solution in the guide. If the solution is in another methodological material of the section, check that the section description does not retell it.

## The three processing steps {#layers}

The platform prepares a course in three steps. On the screen they are called layers.

- **Layer 1 — turning into text.** Videos, presentations, texts, web pages and code become text that the platform's assistants work with.
- **Layer 2 — the structure of a material.** The text is divided into meaningful parts; each gets a title, a short summary and concepts. From them, a short summary of the whole material is put together.
- **Layer 3 — section descriptions by the Methodist.**

The platform goes through layers 1 and 2 by itself, right after a material is uploaded. The exception is materials with code: their processing starts when you confirm the roles of the files (see [Materials with code](code-materials.md#confirm)). The "Ready (Готово)" state next to a material means processing has finished.

Heavy processing — above all videos and large materials — is done when the order of jobs allows it and resources are free. At peak hours this can take up to a day; usually it is much faster.

You start layer 3 yourself: right-click the course card and choose "Generate description (Згенерувати опис)". Starting from the course card covers the whole course.

The menu item "Process materials (Обробити матеріали)" with the caption "Layer 1 + 2 (Шар 1 + 2)" is not a required step before the Methodist. It is needed only when the section has materials in the "Error (Помилка)" state: the item runs their processing again, and only in this section, without its subsections.

## The section description — what the Mentor works from {#summary}

The section description is written by the Methodist from the section's materials, and you can correct it. The Mentor reads four of its fields — "Description", "Learning objectives", "Success criteria" and "Common mistakes" — plus the core concepts of the section and the course. It takes them once, when it puts together the list of criteria — for assignments of all types, including a project. The other fields are for you: they show how the Methodist understood the section, but they do not affect the review.

As of January 2027, the Mentor assesses work of the "Short assignment", "Assignment" and "Project" types against the list of criteria, as described below and on the [Assignments](tasks.md#review) page. What to write in the description fields and how to edit them — on the page [Section descriptions: the Methodist](methodist.md).

**The assignment's list of criteria** is put together separately for each assignment — from the text of the assignment itself, the section's guide, four fields of its description and the core concepts of the section and the course — when you press "Compose the list now (Скласти перелік зараз)", and it is shared by all students. Until there is a list, the assignment takes no work. A change to the description or the guide after that does not reach the list by itself. More — [Assignments](tasks.md#criteria).

And one more rule worth knowing before you run the Methodist for the first time. A material or test added after the run marks the section description as outdated: the label "materials changed (матеріали змінились)" appears on the section card. Running the Methodist again rewrites only such sections, but in them it erases your edits and removes the approval. The change goes upwards: a material added to a lesson makes the descriptions of the lesson, the block above it and the whole course outdated.

Hence the two rules that [The author's path, step by step](index.md#steps) starts with: first all materials and tests, then the Methodist, then editing the descriptions; and get the guide and the description of a section with an assignment right before you compose the criteria.
