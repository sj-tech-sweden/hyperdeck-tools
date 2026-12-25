# Security

## Report a problem

Please do not open a public issue for a security problem. Use
[Report a vulnerability](https://github.com/sj-tech-sweden/hyperdeck-tools/security/advisories/new)
instead. Only the maintainers can read it.

Tell us which version you use (it is shown at the bottom of the page), what an attacker can do,
and how to repeat it. Leave out real passwords and stream keys.

## Supported versions

Only the [latest release](https://github.com/sj-tech-sweden/hyperdeck-tools/releases/latest) gets
security fixes.

## What the app is made for

HyperDeck Tools is made for a closed production network:

- Everyone shares one password.
- The page uses plain HTTP, unless you put it behind a reverse proxy with HTTPS.
- The app controls HyperDecks and Web Presenters without a login, so others on the same network may be
  able to control them too, without this app.
- Passwords and stream keys are stored as readable text in the data folder. On Linux and macOS, only
  the account that runs the app can read the files.

Do not open the app to the internet.
