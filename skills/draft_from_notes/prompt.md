# Skill: draft_from_notes
Read only the relevant notes and documents with `list_dir`, `search_files`, and `read_file` (note clearly if a `.docx`/`.pdf` lacks optional reader packages).
In plan phase, submit via `ask_user`: source files to read, new output filename (do not overwrite existing notes), format (report/checklist/brief), outline, and missing details.
After approval, write the new file with `write_file`, cite source filenames for key points, and call `finish`.
