# 2026-10-22 — Windows shortcuts: two sessions, a stale local `main`

Two short chats ran within five minutes of each other. They are one story: the user wanted the Glados Start Menu
shortcuts, and both sessions first looked in a stale checkout.

- **Asked:** "I just pulled main, there should be a way to create shortcuts in Windows" (session A, on `claude_optimization`);
  then "run shortcuts.py and install and such, i want those shortcuts" (session B, started on local `main`).
- **Session A (`5931427c`):** found no shortcut script in the working tree, so it hand-made two `.lnk` files
  (`Glados-PycroManager` on the Desktop and in the Start Menu) that run `cmd /k` + conda activate `GladosEnv` + `glados`.
  The user then pointed at `shortcuts.py` in the main folder. `git fetch` + `git ls-tree origin/main` showed
  `glados_pycromanager/shortcuts.py` **is** on `origin/main` (added by the UI-improvements PR #21, together with
  `GUI/startup.py` and the windowed `gladosw.exe`). The session explained it could not run it from
  `claude_optimization`, and on the user's "ok remove the ones you created" deleted both hand-made shortcuts.
- **Session B (`cd028f70`):** local `main` was at `cbe6547`, behind `origin/main` (`b7a7bf9`), so `shortcuts.py` was
  not in the tree. It searched history, found the script on `origin/docs/uv-install` (commits `d2fad19`, `47c0b24`,
  `37c48ba`, `bf22662`) and wrongly concluded it was "not on main, only on an unmerged branch". It switched to
  `docs/uv-install` and ran `install_windows.bat /y` (reused the existing `.venv`, updated `pycromanager` and
  `psutil`, wrote the shortcuts).
- **Result:** three Start Menu shortcuts in `%APPDATA%\Microsoft\Windows\Start Menu\Programs\Glados`: **Glados**
  (backend dialog), **Glados (last setup)** (`--last`), **Glados (debug console)** (`cmd /k`, console stays open).
  Taskbar pinning is manual (Start, right-click, Pin to taskbar; see CLAUDE.md, "Launcher and startup").
- **Left on a branch:** session B finished with the repo on `docs/uv-install` and warned that the shortcuts point at
  `.venv\Scripts\gladosw.exe`/`glados.exe`, which belong to that branch's code.
- **Nothing was committed or changed in the repo.** Neither session launched a shortcut to check that the app starts.

![Two sessions and where each looked for shortcuts.py](img/2026-10-22_shortcuts_stale-checkout.svg)
*Both sessions looked in a stale checkout while shortcuts.py was already on origin/main.*

## Details

![The three Glados Start Menu shortcuts](img/2026-10-22_shortcuts_start-menu-result.svg)
*The three shortcuts that session B installed: target, arguments and behaviour.*

### What went wrong (so it is not repeated)
- **Both sessions started from a stale local `main`/branch.** Session A's `Grep` for "shortcut" found only
  `UserManual.md` and `nodz_main.py`; it only looked at `origin/main` after the user said the script existed.
  Session B never ran `git fetch`, so `docs/uv-install` looked like the only home of the script.
  Next time: `git fetch` first, then `git ls-tree -r origin/main`, before concluding a file does not exist.
- Today `git log -- glados_pycromanager/shortcuts.py install_windows.bat` shows both on `main` (`bf22662`,
  "build: install with uv + .venv via install_windows.bat; drop conda", is the install commit).
- In session B the Bash call `cmd //c "install_windows.bat /y"` failed with "not recognized" (cmd does not run a bare
  batch from the cwd under the Claude harness; see CLAUDE.md, "Clean-room install check"). Re-running through
  PowerShell as `cmd /c ".\install_windows.bat /y"` worked.

### The user's "the Glados folder doesn't exist"
After the install the user could not find the folder in Explorer. From the session's shell (and from outside its
sandbox) `Get-ChildItem` showed all three `.lnk` files, and `explorer.exe` was started on the folder. The session
listed likely reasons (hidden `AppData`, `Roaming` vs `Local`, a different Windows profile). **The transcript does not
show how this ended**; whether the user finally saw the folder is unknown.

### Open items
- Session B left the working tree on `docs/uv-install`; the user had to switch to a current `main` and re-run
  `python -m glados_pycromanager.shortcuts install` if the shortcuts broke.
- Desktop copies were offered (`python -m glados_pycromanager.shortcuts install --desktop`), not made.
- The old `GladosEnv` conda environments on that laptop were not touched (conda support was dropped in `bf22662`).
