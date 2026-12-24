# Root cause first

- Reproduce any anomaly and identify its cause with a file and line, log entry or repeatable command.
- Fix the underlying problem for all affected cases in this run and add a regression check.
- When two fixes in a row fail the same check, stop fixing and test the assumption both rest on.
- Use a workaround only when blocked, and report the evidence, the real fix and the named blocker.
- Return each feasible follow-up to the same session before declaring the task complete.
