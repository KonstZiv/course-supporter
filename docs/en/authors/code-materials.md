---
title: Materials with code
language: en
role: authors
keywords:
  - authors
  - materials with code
  - archive
  - file roles
  - programming courses
last_updated: 2026-12-27
---

# Materials with code

*For programming courses.* Code is uploaded to a section just like other materials: as a separate file or as a whole project in an archive. There is one difference — before processing, you decide which files of the project matter for the lesson's topic. This determines what the Methodist and the Mentor will know about your code and how much processing will cost.

## What you can upload {#formats}

- **A separate code file** — for example, an example for a lecture.
- **A zip archive** — a whole project: up to 100 MB, up to 200 MB unpacked, up to 1000 files.

The platform processes a separate file as a one-file project, so everything said below about file roles applies to it too.

Like any material, code has a role from the "Document type (Тип документа)" window: the student sees an educational material, but not a methodological one ([Materials](materials.md#role)). Upload a model solution with the "Methodological (Методичний)" role. A starter project for a "Project" assignment is something else — the starter archive ([The project and the starter archive](tasks.md#project)).

When unpacking, the platform itself removes the service folders of the environment and the editor and the files that did not pass the security check; they cannot be brought back. An archive inside an archive is not unpacked. Images and other files that are not code are not read in a material with code: if they are needed for the topic, upload them as separate materials.

## File roles {#roles}

Each file of the project has one of three roles.

| Role | What the platform does with the file | For which files |
|---|---|---|
| "Full (Повний)" | reads it in full; it is the full files that make up the Mentor's knowledge of the lesson and the list of the lesson's concepts | your code that reveals the main ideas of the section |
| "Auxiliary (Допоміжний)" | reads it, but as secondary: none of its concepts will become a main concept of the lesson, and the Mentor keeps the file only as reference background | your code within the project that is not central to the topic |
| "Not essential to the topic (Несуттєвий для теми)" | does not read the content: only the file's name in the project tree stays in the course | generated files, third-party libraries, build settings, dependency lists, trivial files |

Roles concern only how the platform understands the course. The student downloads the archive in full, without any cuts.

Do not make everything full. The more full files there are, the more expensive both the processing of the material, which you pay for, and the reviews of homework become, and the Mentor's attention gets spread thin. But do not cut too much either: keep full everything that really concerns the lesson's topic.

## Confirm the roles {#confirm}

After uploading, the platform analyses the project and proposes the roles itself: your own code — "Full", everything else — "Not essential to the topic". It never proposes the "Auxiliary" role — only you set it. Until the roles are confirmed, the material is in the "Awaiting confirmation (Очікує підтвердження)" state, and processing does not start. Students do not see such a material until you confirm the roles and processing is finished.

1. Open the section panel and press "Confirm roles (Підтвердити ролі)" in the material's row.
2. On the "File roles of the material (Ролі файлів матеріалу)" page, review the list and change the roles where needed. To set a role for all files of a folder at once, use "Set for the whole folder: (Задати всій теці:)".
3. Press "Confirm and process (Підтвердити й обробити)" — processing will start.

On the first visit, the page shows the explanation itself; you can open it again with the "Why this? (Навіщо це?)" link. If the platform removed anything while unpacking, the page says how many files were removed.

Roles are set once: after processing, they can be changed only by deleting the material and uploading it again — and units will be charged again for the new processing ([Who pays for processing](materials.md#cost)).

## What was not read {#not-read}

After processing, a block "… files not read (… файлів не прочитано)" may appear in the material's row. Expand it: it lists the files and the cause for each. Almost always everything is fine — it includes service files, libraries, images, files that are too large and files you yourself marked "Not essential to the topic". Only two causes are worth a closer look:

- "Encoding not recognised — the text could not be read." («Кодування не розпізнано — текст прочитати не вдалося.») — save the file in UTF-8 encoding;
- "The content of the file does not match its extension." («Вміст файлу не відповідає його розширенню.») — give the file the right extension.

Then delete the material and upload the corrected archive again. If everything was read, there is no block.

Next — [Assignments](tasks.md).
