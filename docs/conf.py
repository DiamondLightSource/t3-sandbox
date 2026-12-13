"""Sphinx configuration for t3-sandbox."""

from importlib.metadata import version as distribution_version
from os import environ

project = "t3-sandbox"

# Match the directory published by the Pages workflow, including tag prefixes.
ref = environ.get("GITHUB_REF_NAME", "main")
version = ref.removeprefix("image-")
release = (
    version
    if environ.get("GITHUB_REF_TYPE") == "tag"
    else distribution_version(project)
)

extensions = ["sphinx_copybutton", "myst_parser"]
nitpicky = True

# Set copy-button to ignore python and bash prompts
# https://sphinx-copybutton.readthedocs.io/en/latest/use.html#using-regexp-prompt-identifiers
copybutton_prompt_text = r">>> |\.\.\. |\$ |In \[\d*\]: | {2,5}\.\.\.: | {5,8}: "
copybutton_prompt_is_regexp = True

html_theme = "pydata_sphinx_theme"
github_repo = "t3-sandbox"
github_user = "DiamondLightSource"
switcher_json = f"https://{github_user}.github.io/{github_repo}/switcher.json"
html_theme_options = {
    "logo": {
        "text": project,
    },
    "use_edit_page_button": True,
    "github_url": f"https://github.com/{github_user}/{github_repo}",
    "switcher": {
        "json_url": switcher_json,
        "version_match": ref,
    },
    "check_switcher": False,
    "navbar_end": ["theme-switcher", "icon-links", "version-switcher"],
    "navigation_with_keys": False,
}

# A dictionary of values to pass into the template engine’s context for all pages
html_context = {
    "github_user": github_user,
    "github_repo": github_repo,
    "github_version": ref,
    "doc_path": "docs",
}

# If true, "Created using Sphinx" is shown in the HTML footer. Default is True.
html_show_sphinx = False

# If true, "(C) Copyright ..." is shown in the HTML footer. Default is True.
html_show_copyright = False

# Logo
html_logo = "images/dls-logo.svg"
html_favicon = html_logo
