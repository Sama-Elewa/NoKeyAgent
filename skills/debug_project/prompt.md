# Skill: debug_project
Inspect code and logs with `list_dir`, `search_files`, and `read_file` to isolate the root cause. Do not edit files or run commands during the plan phase.
Submit a plan via `ask_user` covering: suspected root cause (relative paths and line numbers), minimal edits proposed, reproduction/test commands, and edge cases.
After approval, apply minimal edits via `replace_in_file`, run targeted verification via `run_command`, report results, and call `finish`.
