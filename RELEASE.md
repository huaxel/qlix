# Preparing a release

`qlix` is MIT-licensed. Source provenance is documented in [docs/PROVENANCE.md](docs/PROVENANCE.md). Qlik is not the publisher of this package.

1. Choose a new version if the same version was ever uploaded. Check PyPI name acceptance separately; a missing listing does not reserve the name.
2. Verify, build and check the artifacts from the intended clean source revision with the one gate that CI and the publish workflow run. `mktemp -d` gives you a private output directory:

   ```bash
   bash -c 'out=$(mktemp -d) && bash scripts/check-project.sh "$out"'
   ```

   The gate refuses a non-empty output directory, so leave existing files alone and rerun into a fresh one rather than reusing leftovers. It also requires `openssl` on `PATH`, because the loopback mutual TLS tests would otherwise skip. It syncs the locked dependencies and runs Ruff lint and format check, mypy, the Python suite, both Node suites, the build, `twine check --strict` on the exact wheel and sdist, and the installed-wheel smoke, in that order. The gate prints the path, and that path holds the only two verified artifacts: one wheel and one sdist.
3. Review that pair. Check they contain `LICENSE` and `License-Expression: MIT`, review the artifact file lists for deployment configuration, credentials, data, and local build debris, and record both digests of those exact files. The installed-wheel smoke already ran inside the gate, outside the checkout and without Qlik configuration. It checks the bundled guide, catalogue import and lookup, QVD schema export, offline QVS and sheet failures, and the MCP reference tool.
4. Upload only after explicit release approval. If using PyPI Trusted Publishing, use the authorized repository and release workflow. After PyPI accepts the upload, a tag-triggered run also creates the matching GitHub release with the same two files. Do not copy tokens into source, tool arguments, or terminal logs.
5. After release, lock Atom against the approved published version before removing its duplicated generic implementation. See [CUTOVER.md](CUTOVER.md).
