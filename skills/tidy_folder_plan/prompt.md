# Skill: tidy_folder_plan
Inventory the folder with `list_dir` and inspect ambiguous files lightly with `search_files`/`read_file`. Make no changes before approval.
Submit a plan via `ask_user` listing: proposed folder tree, exact move/rename map (`old -> new`), conflict handling, commands needed, and risks (such as broken paths or imports). Never delete files automatically.
After approval, apply only approved moves/renames, verify with `list_dir`, and call `finish`.
