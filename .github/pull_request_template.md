## Summary

<!-- What changed and why? Include exact files, edge cases, or bug repros. -->

## Verification

- [ ] `uv run pytest` passes offline with zero warnings
- [ ] `ruff check src tests` passes cleanly
- [ ] `mypy src tests` passes cleanly (`strict = true`)
- [ ] Secret hygiene checked: `.env` is git-ignored (`git status --ignored`) and zero API keys (`ak_[A-Za-z0-9_-]+`) appear in the diff
- [ ] No unintended `--submit` call was executed against the 3-attempt quota

## Spec & Docs Alignment

- [ ] Scoring rules, thresholds, and alert lists still match the assessment spec (zero silent behavior drift)
- [ ] `README.md` flags, env vars, and architecture notes stay in sync with code changes
- [ ] Runtime remains Python `>= 3.10` standard library only (`dependencies = []` in `pyproject.toml`)
