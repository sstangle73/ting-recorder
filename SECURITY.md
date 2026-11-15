# Security

## Reporting a vulnerability

Please report a security problem privately, not in a public issue. This project lives on [GitLab](https://gitlab.com/sstangle73/ting-recorder) and is mirrored to GitHub, and either route works:
- **[Report a vulnerability](https://github.com/sstangle73/ting-recorder/security/advisories/new)** on the GitHub mirror's *Security* tab, or
- a [GitLab issue](https://gitlab.com/sstangle73/ting-recorder/-/issues/new) marked **confidential**.

Only you and the maintainer see either one. Say what you can of:
- the version or commit, and how the recorder was run (Docker, token on or off);
- how to reproduce it, or a proof of concept;
- what someone could do with it.

## What happens next

- You'll hear back within 7 days.
- Once it's confirmed, it gets fixed and the fix is described in the release, crediting you unless you'd rather not be named.
- Please keep it private until a fix is out, or for 90 days after your report, whichever comes first.

This is a one-person project, and reports aren't paid.

## Supported versions

Only the latest `main` gets fixes.

## What's in scope

The recorder: its pages, the API, the CSV export, the Docker image and the MQTT bridge. These matter most:
- **The token and browser sessions:** anything that reaches a page, the API or the export without the token or a session while a token is set, other than `/health`, `/metrics`, `/static/`, `/manifest.json` and `/login`; anything that reads, leaks or replaces the token; or a session that outlives a token change or can be forged. No header a client can set (`Sec-Fetch-Site`, `Origin`, `Referer`, `X-Forwarded-For`) is meant to count.
- **The Ting account:** anything that exposes the e-mail, password or Cognito tokens the recorder holds, or makes it sign in more often than its limits (6 an hour, and a 6-hour hold after a refusal).
- **The stream:** anything that makes the recorder send the stream's release command, which would cut off the Ting app's live view.

Out of scope: a recorder run with no token set (the README says it's then open to anyone who can reach it), `/metrics` and `/health` being readable without the token (documented, for scraping on a LAN), a deployment without TLS, and denial of service by sheer volume.
