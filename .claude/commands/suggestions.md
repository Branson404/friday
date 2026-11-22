---
description: Review automation suggestions
---

Look for repeated manual work worth automating: recurring requests in `python3 scripts/history.py search` and `tail`, open signals (`memory.py signal list`), and jobs already in `config/schedule.yaml` (avoid duplicates). List up to five numbered suggestions, each with the trigger, the output and how to test it.
`accept N` means draft that job (as in /blueprint) and show it for approval; it does not install anything by itself. `dismiss N` means note it so it is not suggested again, saved as a `memory.py remember preference` entry only after they confirm. Suggestions are advice; nothing runs or is saved without their yes.

Request arguments

$ARGUMENTS
