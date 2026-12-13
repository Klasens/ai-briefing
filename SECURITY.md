# Security

Please report a vulnerability privately, through GitHub's **Report a vulnerability** button on
this repository's Security tab, not in a public issue. Include what is affected, how to reproduce
it and what an attacker could do. You will get a reply within a week.

AI Briefing is meant to run on your own machine or server. Things worth knowing:

- The reader binds to `127.0.0.1` by default. If you publish it, put it behind a reverse proxy
  with TLS, and set `AINEWS_READER_USER` and `AINEWS_READER_PASSWORD` if it should not be public.
- Keys live only in `.env`, which is git-ignored. Never commit it.
- An ntfy.sh topic is readable by anyone who knows its name: use a long, unguessable one.
- Only the latest release is supported.
