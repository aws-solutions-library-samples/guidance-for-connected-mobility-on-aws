# Contributing Guidelines

Thank you for your interest in contributing to this project. We welcome
contributions from the community to make this guidance better for
everyone.

This document outlines the process and conventions for contributing.

## Code of Conduct

This project has adopted the
[Amazon Open Source Code of Conduct](https://aws.github.io/code-of-conduct).
For more information see the
[Code of Conduct FAQ](https://aws.github.io/code-of-conduct-faq) or
contact opensource-codeofconduct@amazon.com with any additional
questions or comments.

## Reporting Bugs / Feature Requests

We welcome you to use the GitHub Issue tracker to report bugs or suggest
features.

When filing an issue, please check
[existing open issues](https://github.com/aws-solutions-library-samples/guidance-for-connected-mobility-on-aws/issues)
and [recently closed issues](https://github.com/aws-solutions-library-samples/guidance-for-connected-mobility-on-aws/issues?utf8=%E2%9C%93&q=is%3Aissue%20is%3Aclosed%20)
to make sure somebody else hasn't already reported the issue. Please try
to include as much information as you can. Details like these are useful:

- A reproducible test case or series of steps
- The version of code being used
- Any modifications you've made relevant to the bug
- Anything unusual about your environment or deployment

## Contributing via Pull Requests
Contributions via pull requests are much appreciated. Before sending us a
pull request, please ensure that:

1. You are working against the latest source on the `main` branch.
2. You check existing open and recently merged pull requests to make
   sure someone else hasn't addressed the problem already.
3. You open an issue to discuss any significant work — we don't want
   you to waste time on a change we're unlikely to merge.
4. You have kept credentials, private keys, AWS account IDs and private
   hostnames out of your change, and used placeholders such as
   `123456789012` or `<user-pool-id>` in examples. A fork is public as
   soon as you push it, so run your own secret scanner (gitleaks, for
   example) before pushing. The maintainers scan every change again before
   it reaches this repository, but that can't un-publish your fork.

   If you work from a fork of this GitHub repository, that is all you need
   to do. You don't need `make install-hooks`: in a clone without the
   maintainers' scanner configuration (it is not published), the hook skips
   git-defender and the staged scan and prints a reminder to run your own
   scanner.

   Maintainers install the repo-local pre-commit guard once per clone:

   ```bash
   make install-hooks
   make verify-hooks   # confirms it is actually active
   ```

   It scans your staged files for secret-scanner findings before the commit
   lands (~1s). If it blocks you, **fix the content** — do not add a
   `scan_exclude` entry, since that makes the file ship *unexamined*. It
   sets `core.hooksPath` for this repository only; git-defender otherwise
   owns that path, so the hook invokes git-defender first and fails closed
   if it is missing rather than skipping it. See
   `docs/deployment-reference.md` § *Local pre-commit guard*.

To send us a pull request, please:

1. Fork the repository.
2. Modify the source; please focus on the specific change you are
   contributing. If you also reformat all the code, it will be hard for
   us to focus on your change.
3. Ensure local tests pass.
4. Commit to your fork using clear commit messages.
5. Send us a pull request, answering any default questions in the
   pull request interface.
6. Pay attention to any automated CI failures reported in the pull
   request, and stay involved in the conversation.

GitHub provides additional documentation on
[forking a repository](https://help.github.com/articles/fork-a-repo/) and
[creating a pull request](https://help.github.com/articles/creating-a-pull-request/).

## Finding Contributions to Work On

Looking at the existing issues is a great way to find something to
contribute on. As our project, by default, uses the default GitHub
issue labels (enhancement / bug / duplicate / help wanted / invalid /
question / wontfix), looking at any
['help wanted'](https://github.com/aws-solutions-library-samples/guidance-for-connected-mobility-on-aws/labels/help%20wanted) issues is a great place to start.

## Licensing

See the [LICENSE](LICENSE) file for our project's licensing. We will
ask you to confirm the licensing of your contribution.
