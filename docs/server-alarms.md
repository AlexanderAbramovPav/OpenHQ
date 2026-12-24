# Alarms sent by your servers

HQ runs on your computer. When the computer sleeps, HQ sees nothing. This optional script runs on a server instead, looks at your other servers, sites and disks, and sends the message itself. A dead server cannot report its own death, so let two servers watch each other.

It sends one message when a check has failed three times in a row and one when it works again. When a server is down, the checks that need it stay quiet. It uses Python 3.8+ without packages and calls no model.

## Set it up

The files are in `~/.claude/openhq/server-watch/` after the install, and in `templates/server-watch/` of the kit.

1. Copy `server-watch.py` to `/usr/local/sbin/` on the server and `server-watch.example.json` to `/etc/server-watch/config.json`. Edit the config.
2. Put the address of your chat's incoming webhook into `/etc/server-watch/webhook-url` and run `chmod 600` on that file. The address is a secret: anybody who has it can write to your chat.
3. Send a test message: `python3 /usr/local/sbin/server-watch.py --test`.
4. Run it every two minutes, in `/etc/cron.d/server-watch`:

```
*/2 * * * * root python3 /usr/local/sbin/server-watch.py
```

To remove it, delete that cron file, the script, `/etc/server-watch/` and `/var/lib/server-watch/`.

## The config

| Key | Meaning |
| --- | --- |
| `name` | the name of this server in the messages |
| `fails` | failed looks in a row before the alarm (default 3) |
| `checks[].tcp` | `host:port`, or a list of which one must answer |
| `checks[].http` | a URL that must answer with success, and with the text in `contains` when you set it |
| `checks[].disk` | a path on this server and `max_percent` |
| `checks[].needs` | an earlier check; while that one is down, this one says nothing |
| `checks[].means` | one sentence for the reader: what does not work now |
| `own_network` | `host:port` pairs outside your servers; when none answers, the server's own network is down and the look is skipped |
| `send.webhook_file` | a file with the webhook address. The message goes out as JSON in the field `send.field` (`text` for Slack and Mattermost, `content` for Discord). `send.extra` adds fixed fields |
| `send.command` | instead of a webhook: a command that gets the message on stdin, for example `["mail", "-s", "Server alarm", "root"]` |
