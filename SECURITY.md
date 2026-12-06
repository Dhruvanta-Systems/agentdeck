# Security policy

## Reporting a vulnerability

Please report it **privately** with a GitHub private security advisory: open the repository's
**Security** tab, choose **Report a vulnerability**, and describe the issue. Do not open a public
issue or pull request for a vulnerability, and please do not send reports by email.

Include what you found, how to reproduce it (version or commit, platform, steps), and what an
attacker could do with it. You will get an acknowledgement, and a fix or a decision as soon as it
can be assessed; reports are credited in the advisory unless you ask otherwise.

## Scope and what to expect

agentdeck is a local tool that binds `127.0.0.1` only. In scope: reading or writing anything it
should not (path traversal, symlink or race tricks around the edit paths), bypassing the per-launch
one-time code, the Host/Origin/content-type checks or the same-user check, leaking transcript
secrets, and cross-site or DNS-rebinding access. Known, documented trade-offs (see the README,
"Privacy and security" and "WSL") are not vulnerabilities: there is no login for the read-only views,
and on WSL Windows clients are allowed by default.

Only the latest release on the default branch is supported.
