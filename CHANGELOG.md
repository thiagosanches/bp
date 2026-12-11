# Changelog

## Unreleased

- Add `firefox_agent.py`, a prompt-driven Firefox runner built on WebDriver BiDi
  that clones an existing profile to keep the logged session, with no Playwright
  and no site specific selectors.
- Add tests for action parsing, profile discovery, profile copying and the agent
  loop.
- Document the Firefox runner in the README.
