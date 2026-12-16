# Contributing to Wippen

Community pull requests are welcome, including small fixes to examples and
explanations. Bug fixes, regression tests, and reports from trying Wippen on
your platform all help.

## Find something to work on

- Check the [open issues](https://github.com/Sumire-no-kai/Wippen/issues) for
  existing work. If you are new to the code, the
  [core walkthrough](docs/core-walkthrough.md) follows a task through the agent loop.
- For a bug, use the [bug report template](.github/ISSUE_TEMPLATE/bug.md). Include
  your Wippen version, operating system, reproduction steps, and what you expected
  to happen. Remove credentials and private content before sharing session logs.
- For a larger feature or a change to public behaviour, open a
  [feature issue](.github/ISSUE_TEMPLATE/feature.md) to discuss the use case and
  scope before implementing it. The [project plan](docs/plan.md) records current
  priorities and design decisions.

## Set up and test locally

Fork the repository and clone your fork. Run the commands from the repository
root with Python 3.13, the version used in CI.

**macOS and Linux**

```sh
python3.13 -m venv .venv
.venv/bin/python -m pip install -e '.[test]'
.venv/bin/python -m unittest discover -s tests
```

**Windows PowerShell**

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e '.[test]'
.\.venv\Scripts\python.exe -m unittest discover -s tests
```

The test suite can run without a model API key. Start with the tests closest to
your change and include a regression test when you can reproduce a bug. Some
tests depend on the platform. Note which platform you tested and which relevant
checks you skipped in the pull request.

## Open a pull request

1. Create a branch in your fork and keep the change focused. Write the PR and
   repository text in English.
2. Follow the [repository guidance](AGENTS.md). Keep provider-specific behaviour
   in the adapters. If you change what the event log records or how resume uses it,
   update the [session format](docs/session-format.md) alongside the code.
3. Open the PR against `master` and fill in the
   [pull request template](.github/pull_request_template.md). Explain the behaviour
   that changes, link the related issue if there is one, list what you tested,
   and point reviewers to the relevant files.

## Using AI tools

AI tools are allowed, including for generating commit messages and pull request
titles and descriptions. Check that the text accurately describes your
contribution. Mass submission of AI-generated issues or pull requests is
prohibited.

Wippen is licensed under [Apache License 2.0](LICENSE).
