---
name: create-ticket
description: File a ticket on AgentHub's board for Pablo from this task — a finding that is clearly separate work, or a ticket Pablo asked you to write — with `agenthub ticket create`. The ticket records you and this task as its creator, is assigned to Pablo in the first stage and starts no work. Use when Pablo asks for a ticket, or when you find a bug, a missing feature or a follow-up outside what this task was asked.
---

# Create a ticket

## When

- Pablo asked you to file a ticket, or
- you found something that is clearly separate work: a bug, a missing feature, a follow-up outside
  what this task was asked.

Not for a step of this task's own work (do it here), a question for Pablo (ask it in your message),
or work another AI user must do now for this task (the `ask-ai-user` skill). Search first, so an
existing ticket is not filed again: `agenthub search "<a specific word>"`.

## How to write one

- **Title**: one line that says what is to be done.
- **Description**, in markdown, for a reader who has not seen this task:
  - **Goal**: why the work is needed, and where it was found (this ticket, task, file or report).
  - **What to build**: the change, as precisely as you know it.
  - **Acceptance criteria**: a short list of `WHEN … THEN …` lines that say what must be true when
    it is done.

## The command

Write the description to a file with the Write tool, then:

```bash
agenthub ticket create --title "<title>" --description-file <file> --project <name> --label <label>
```

- `--description-file <file>` keeps the text exactly as written. `--description "<text>"` is for
  one plain line only: inside double quotes the shell changes backticks and `$`.
- `--project <name>`: name the project when you know it (a name registered in AgentHub, as in
  `private/harness.yaml`). Without `--project` the ticket has no project, and a ticket's project
  cannot be changed later. An unknown name is refused, and the command cannot register a project.
- `--label <label>`: optional, once per label (`--label bug --label cache`).

## What happens

- The ticket records you and this task as its creator; the board shows it as an AI user's ticket.
- It is assigned to Pablo, lands in the first stage (Backlog) with the default model, and starts no
  work: Pablo assigns it when he wants it done.
- There is no option to assign it, to pick a stage or a model, and no command to edit, move or
  delete a ticket.
- The command prints the new ticket's key (`AH-<n>`).

## In your message

Name the new ticket's key and title in your turn's `message`, with one line on why you filed it
(`Filed AH-31 "Retry the webhook sender on 5xx": found while profiling the queue; separate from
this task.`).
