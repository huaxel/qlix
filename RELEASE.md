# Preparing a release

`qlix` is MIT-licensed. Source provenance is documented in [README.md](README.md). Qlik is not the publisher of this package.

1. Choose a new version if the same version was ever uploaded. Check PyPI name acceptance separately; a missing listing does not reserve the name.
2. Verify and build from the intended source revision with `uv run --extra browser --extra direct ruff check`, `uv run --extra browser --extra direct mypy src`, `uv run --extra browser --extra direct pytest`, `node --test tests/frontend_ui_acceptance.test.mjs`, then `uv build`.
3. Run `uv run twine check --strict` against the exact wheel and sdist. Check they contain `LICENSE` and `License-Expression: MIT`. Review the artifact file lists for deployment configuration, credentials, data, and local build debris; run `bash scripts/check-wheel-skill.sh dist/*.whl` to verify that the installed guide matches the source outside the checkout, without Qlik configuration. Record both artifact digests.
4. Upload only after explicit release approval. If using PyPI Trusted Publishing, use the authorized repository and release workflow. Do not copy tokens into source, tool arguments, or terminal logs.
5. After release, lock Atom against the approved published version before removing its duplicated generic implementation. See [CUTOVER.md](CUTOVER.md).
