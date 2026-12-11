# Changelog

## Unreleased

- Add `firefox_agent.py`, a prompt-driven Firefox runner built on WebDriver BiDi
  that clones an existing profile to keep the logged session, with no Playwright
  and no site specific selectors.
- Add tests for action parsing, profile discovery, profile copying and the agent
  loop.
- Wire the Firefox runner into `/order`: `"browser": "firefox"` is now the default,
  Chrome stays available with `"browser": "chrome"`.
- Add `--record` and `FIREFOX_RECORD_DIR` to save an mp4 of a Firefox run.
- Add `--ask-cvv` and `FIREFOX_ASK_CVV` so the agent can type the security code
  read from the terminal, without storing it.
- Document the Firefox runner and the new order field in the README.
