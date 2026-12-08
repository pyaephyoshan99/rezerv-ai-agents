# Asana payloads (hand-built)

Shapes follow Asana's API reference (webhooks, events, tasks, stories, attachments, custom fields).
All GIDs, names and texts are made up. No real workspace data and no credentials.

- `event.task_custom_field_changed.json`: a compact webhook/Events API event: a task's custom field changed.
- `event.comment_added.json`: a comment story added to a task.
- `task.json`: `GET /tasks/{gid}` `data` with the four agent fields.
