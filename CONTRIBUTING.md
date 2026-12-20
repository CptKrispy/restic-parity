# Contributing

Thanks for looking. This tool sits next to people's backups, so changes
are held to a few habits. They apply to people and AI agents alike.

1. **Read the ground rules** at the top of [CLAUDE.md](CLAUDE.md). They
   beat everything else, including this file.
2. **Throwaway repositories only.** Tests build their own restic repos in
   temp folders (`tests/harness.py`). Never point code under development at
   a real backup.
3. **Plan first** for anything bigger than a small fix: open an issue with
   what you'd change and why, especially if it touches the repository.
4. **Keep it plain.** Standard library only, readable code, and comments
   that explain *why*.
5. **Prove the test can fail.** After adding a safety check and its test,
   break the check on purpose and confirm the test fails, then restore it.
   A test that can't fail proves nothing.
6. **Run the suite:** `python3 tests/run_all.py` (needs restic 0.17+ and
   par2 on PATH).
7. If you change a procedure in [docs/RUNBOOK.md](docs/RUNBOOK.md), change
   its test in `tests/test_runbook.py` too.

Security issues that could damage repositories: please open an issue
without the details first and ask for a private channel.
