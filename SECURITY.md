# Security

Please do not open a public issue for a vulnerability. Report it with GitHub's private form (this repository's
**Security** tab, "Report a vulnerability"), or through <https://amigadex.com/contact>, saying only that you have
something to report and how to reach you.

Useful to know: which page or command, what you sent, what happened. Please test on a copy of your own
(`python -m amigadex demo`, then `serve`) rather than on the live site, which is one small server.

What matters most here: visitors' settings and messages, the maintainers' actions, and requests the server makes to
addresses people submit. Plain HTTP staying open is deliberate: many Amiga browsers cannot do today's TLS.
Only the version on `main` is maintained.
