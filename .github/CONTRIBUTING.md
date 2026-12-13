# Contributing

Use Python 3.11 or later and uv 0.13.5 or later. To develop this launcher
inside its own devcontainer, install a trusted copy and its interpreter
outside the mounted parent directory. Test an editable launcher against a
separate disposable project whose binds exclude the launcher and its Python
environment. Review agent edits before running anything on the host.

From a trusted checkout, run

```sh
uv sync --locked
uv run tox -e pre-commit,type-checking,tests,docs
uv build
```

Open `build/html/index.html` to read the docs. The devcontainer sets up
the Python environment. The full suite needs a Linux host with rootless
Podman and Chrome. CI sets `JAIL_NETNS_REQUIRE=1` and rejects any skips.

On a Linux host with uv and rootless Podman, run the provisioning test
separately. It downloads the pinned CLI and installs the sandbox in a
disposable project container.

```sh
uv run --locked pytest tests/provision_host.py
```

To update the [Diamond Light Source Python template](https://github.com/DiamondLightSource/python-copier-template),
run `uvx copier update` from a clean checkout. Review the changes, especially
the devcontainer, the installed wheel check and the browser tests.
