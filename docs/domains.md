# Separate work and personal HQ

Use **one private OS account or VM per domain**. Each runs its own Orca, HQ and workers. A work installation can manage several work repos. It refuses a mixed registry. Public is a third domain if it needs separate access.

The kit checks domain membership and paths. The operating system must deny reads between accounts, including shell commands and helper processes. Setting `HOME`, changing a prompt, using two folders under the same account or choosing a retro filter cannot provide that guarantee. Prefer separate VMs if tools share a desktop, mounts, local services or credentials.

## Set up one side

1. Start in a fresh private account with no inherited sessions, shared folders, global history service or cross-domain tokens. Verify the account cannot read a harmless test file in the other account. Register only its own repositories in Orca. Install the kit from a clean clone in this account. Do this before the first HQ session.
2. In the clone, after `./install.sh`, pin this installation and create a small answers file. Replace the sample path and name with a repo in this account. Use the same name as Orca. Keep the HQ home name distinct.

```sh
umask 077
printf '%s\n' work > ~/.config/openhq/domain
cat > ~/hq-work.toml <<'TOML'
[[projects]]
name = "repo-a"
path = "~/Dev/repo-a"
domain = "work"
autonomy = "brief"

[integrations]
deja = false
hindsight = false

[orca]
register_home = false
register_projects = false
TOML
py=$(cat ~/.config/openhq/python)
setup=~/.claude/skills/openhq-setup/scripts/setup.py
"$py" "$setup" apply --answers ~/hq-work.toml --dry-run
"$py" "$setup" apply --answers ~/hq-work.toml
```

3. Inspect `~/openhq/policy.toml`. The wizard writes the same domain in `[isolation]`, `[repo.openhq]` and `[repo.repo-a]`. Add further repos with `setup.py add-project --domain work --path ~/Dev/repo-b`. The pin is a short lowercase label. Leave it in place. Never relabel a used installation or import an old mixed ledger. Migrate selected records into a fresh environment after review.
4. Launch HQ from this account's HQ home. Set `OPENHQ_DOMAIN=work` in its launcher as a consistency check. The pin selects the domain. A session variable cannot select a different one. Repeat for personal in its own account. Keep the policy, pin, settings and scripts under operator control.

## What is checked

| Boundary | Behavior in a pinned installation |
|---|---|
| Setup and engine startup | Reject mismatched or unlabelled repos, an absent HQ repo, foreign state or policy overrides, and a conflicting session label. Invalid policy stops HQ. After changing membership restart the watcher and sessions. |
| Orca | A worktree listing with any unknown project or path outside this home is refused before triage. Starts require a registered repo. A task records its domain. Resume refuses legacy or mismatched tasks. |
| HQ files | A Python audit hook checks opens, directory scans and SQLite connects against the resolved account home, including symlinks. It permits Python and system resources. The installed HQ file hook checks explicit file and search paths. |
| Workers | HQ generates Claude settings with the domain, original deny rules and a required PreToolUse hook for file tools. A missing pin, malformed request or outside path is refused. Other executor types are disabled in pinned mode until they have equivalent checks. |
| Extra readers | Keep retro, backups, transcript search, local indexes and derived recall in the same private environment. Use distinct service instances and credentials. The retro and bundled recall readers use the same Python file gate. History tools require explicit opt-in. Set the private Hindsight bank to the exact domain label. The bundled client refuses bank and environment overrides. Leave integrations off until their data and network access are isolated. |

Keep `~/.claude/projects` (transcripts and memory), `~/Documents/HQ` (knowledge), `~/.local/state/openhq` (ledger, graph, reports, briefs, archives and mirrors), and **both** indexes private. No shared vector database, search daemon, browser profile, cloud sync, terminal server or cross-domain API access. A hook cannot inspect a subprocess, an MCP result, a network response or a preloaded context. Filesystem checks alone cannot stop a malicious writer changing the policy or racing a symlink. OS containment remains necessary.

## Prove the boundary before use

In the work account, these negative checks should print a domain mismatch and a deny decision, respectively.

```sh
cd ~/openhq
OPENHQ_DOMAIN=personal python3 ~/.claude/skills/openhq/scripts/hq.py asks
printf '{"cwd":"%s","tool_name":"Read","tool_input":{"file_path":"../../outside"}}' "$PWD" |
  sh ~/.claude/hooks/hq-domain.sh --required
```

Run `asks` with the correct label as a positive control. Verify that a unique synthetic phrase in the other account is absent from both search tools, the briefing, backups and the agent's context. Try an OS-level read from a worker shell as well. If it succeeds, stop and fix the account or VM boundary before adding real data.

On upgrade, merge the domain hook from `.claude/settings.json.kit-new`. Existing informational `domain` labels alone leave legacy installs unpinned. The pin is operator-owned. Remove it only when decommissioning the account.
