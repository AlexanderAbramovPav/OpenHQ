# Runbooks: how I do things

HQ reads this file before it tells an agent or you how to do something on this machine: `hq.py runbook <key>` prints an entry, and `hq.py relay --text "<command>"` checks a command before HQ passes it on (0 = matches an entry, 1 = unknown: verify first, 2 = an old way: refused). One entry per task. HQ adds entries only after it verified them.

<!-- Format (one block per entry; the fields are optional except owner):

## vpn
owner: vpn-up
where: ~/.local/bin/vpn-up (wraps the vendor CLI)
stale: vendor-cli login, old-vpn connect
source: README of the infra repo
since: 2026-01-15
Free text below the fields is shown with the entry.

## secret-entry
owner: security add-generic-password -U -s <service> -a "$USER" -w
where: macOS Keychain (login keychain); read back with security find-generic-password -s <service> -w
stale: pasting the key into chat, an .env in a repo, a plist, a shell rc file
since: 2026-11-07
The owner types the secret into the prompt of that command themselves (`-w` with no value asks for it), in their
own terminal: an agent never sees it, prints it or writes it to a file. A job reads it in its wrapper script at run
time (`KEY=$(security find-generic-password -s <service> -w)`), never from the plist.
-->
