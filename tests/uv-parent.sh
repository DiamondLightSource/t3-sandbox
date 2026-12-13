# Run in disposable clones in the T3 jail and in the offline wrapper test.
set -eu
for name in one two; do
    cd "$name"
    # A real, usable host environment must never become uv pip's fallback.
    test ! -e .venv
    uv venv --offline .venv
    .venv/bin/python -c 'import sys; assert sys.prefix.endswith("/.venv")'
    python3 - "$name" <<'PY'
import sys, zipfile

name = "only_" + sys.argv[1]
info = name + "-1.dist-info/"
with zipfile.ZipFile(name + "-1-py3-none-any.whl", "w") as wheel:
    wheel.writestr(name + ".py", "")
    wheel.writestr(info + "WHEEL", "Wheel-Version: 1.0\nTag: py3-none-any\n")
    wheel.writestr(info + "METADATA", f"Metadata-Version: 2.1\nName: {name}\nVersion: 1\n")
    wheel.writestr(info + "RECORD", "")
PY
    wheel=only_$name-1-py3-none-any.whl
    if uv pip install --offline "$wheel"; then exit 1; fi
    if uv --preview-features pylock pip install --offline "$wheel"; then exit 1; fi
    uv pip list --offline --python .venv/bin/python
    # This is a script argument, not the pip subcommand. It must work before sync.
    uv run --offline python -c 'import sys; assert sys.argv[1] == "pip"' pip
    uv sync --offline
    uv pip install --offline "$wheel"
    .venv/bin/python -I -c "import importlib.util as u; assert not u.find_spec('only_$name')"
    cd ..
done
for name in one two; do
    cd "$name"
    uv run --offline python -I - "$name" <<'PY'
import importlib.util, sys

assert [n for n in ("one", "two") if importlib.util.find_spec("only_" + n)] == [sys.argv[1]]
PY
    cd ..
done

# A shell activation survives cd. Syncing two must not remove one's packages.
cd one
active="$PWD/.venv"
VIRTUAL_ENV="$active" uv pip install --offline only_one-1-py3-none-any.whl
cd ../two
VIRTUAL_ENV="$active" uv sync --offline
../one/.venv/bin/python -I -c 'import only_one'
# Exact sync removed the extra package from two. Restore it for recreation checks.
uv pip install --offline only_two-1-py3-none-any.whl
