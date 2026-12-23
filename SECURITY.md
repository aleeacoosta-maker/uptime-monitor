# Security policy

Please report vulnerabilities privately, with **Security → Report a vulnerability** on this
repository, not in a public issue. Only the latest release gets fixes.

What to expect from the design:

- The plugin runs in PhoneBox's sandbox, without network access, and reads only the values whose key
  starts with `uptime-monitor`. It writes every value as text.
- The monitor's API listens on `127.0.0.1` by default and has no login. Do not expose it to the
  internet; put a proxy with authentication in front of it if you need remote access.
- Secrets are read from `.env` and are never logged.
