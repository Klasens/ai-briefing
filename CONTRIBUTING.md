# Contributing to AI Briefing

Thanks for taking a look. AI Briefing is a small, self-hosted project with one maintainer, so the
bar for a change is that it keeps the project small and dependable.

## Before you start

- **Bugs:** open an issue with what you ran, what you expected and what happened (`ainews status`
  output helps; remove any keys or addresses first).
- **Features:** open an issue to discuss it before writing much code. The project avoids
  classification, ranking machinery and new paid services on purpose.
- **Security problems:** do not open an issue; see [SECURITY.md](SECURITY.md).

## Making a change

```sh
uv sync
uv run ruff check
uv run pytest -q
```

- Tests run offline in a few seconds. A test may not use the network or spend API credits; use the
  fakes already in `tests/`.
- All SQLite access goes through `src/ainews/store.py`.
- Keep changes focused; one pull request, one change. Say in it how you checked it.
- Paid providers (X, DeepSeek) stay optional: with no key, a source is skipped and `ainews status`
  says so.

## How changes land

Pull requests are reviewed here. AI Briefing's main branch is published from the maintainer's own
repository in releases, so an accepted change is applied there and arrives here with the next
release, credited to you in its notes and with a `Co-authored-by` line. The pull request is then
closed with a link to that release.

By contributing you agree that your contribution is licensed under the [MIT License](LICENSE).
