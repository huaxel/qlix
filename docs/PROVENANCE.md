# Provenance and release gate

- Connection broker and lifecycle test patterns: Dotfiles `bin/qlik` and `scripts/tests/qlik-cli.test.py` from the local worktree based on `8a15e10` (including uncommitted broker lifecycle changes).
- Engine client, browser auth, frontend DSL and examples: Project Atom `qlik/tools/`, `python/libs/core/qlik_frontend/`, and `qlik/specs/` at `96805840f` (local extraction). Domain-specific operations and production fixtures are not part of this package.
- License: [MIT](../LICENSE), selected by the owner of the extracted code. `qlix` is an independent project, not an official Qlik product.
- Before a PyPI upload: verify the exact release artifacts, confirm package-name acceptance and branding, and get explicit release approval. Browser SSO and read-only inventory were smoke-tested on one client-managed deployment. The guarded PEM script save, reload, and frontend apply were also smoke-tested on a disposable synthetic app. See [RELEASE.md](../RELEASE.md).
