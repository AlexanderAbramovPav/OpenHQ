# Set up HQ for me

Use this file as the task brief. Work from the cloned repository.

1. Read [the quick start](../README.md) and [the data boundary](domains.md). Identify the host, the intended repos and the permitted domain. Keep a mixed account out of a private install. For another host, start with the [adapter exercise](architecture.md#porting-to-another-host) and stop before live writes.
2. Check Git, Python 3.11+, Claude Code and the running Orca CLI. Run `sh tests/sandbox.sh`. Expect `SANDBOX PASSED` with a disposable HOME and fake Orca.
3. Show `./install.sh --dry-run` and the selected home. With authorization, run `./install.sh`. On upgrade, inspect any `.kit-new` files and preserve user edits.
4. For a private installation, follow [domains.md](domains.md) before starting HQ. Otherwise copy [answers.example.toml](../answers.example.toml) outside Git. Start with one project at `brief`, leave cleanup, GitHub and external memory off, and run setup with `--dry-run`. Set the `kind` of the project, which picks its rule packs. Show the diff before applying. Keep the credentials outside the answers file.
5. Start Claude Code in the HQ home. Check the first briefing against a known workspace. Ask for the open decisions twice. Check that the second reply can say unchanged. Test a small local task only with permission. Check its brief, named result, routes and final status.
6. Report the installed version, home, domain checks, enabled hooks and integrations, test output and undo command. Identify manual steps and the exact missing permission for any blocked step. Never include secret values.

For ongoing work, follow the rules in force (`hq.py rules --hq`, [how the packs work](../skills/openhq/references/rules.md)) and the [brief template](../templates/briefs/task.md).
