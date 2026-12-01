"""Local docs for functions that ship inside tools (no man or tldr page of their own): direnv's stdlib. Written by
LLav Lab from the behaviour of each function. A unit gets these docs only when it runs inside a .envrc that direnv
loads (tool name prefixed "direnv:"), so the novelty floor no longer fires for a harmless .envrc."""

DIRENV = {
    "PATH_add": "Prepends the given directories (relative paths resolve against the .envrc's folder) to PATH while this "
                "folder's environment is loaded; programs in them then take precedence over system commands of the "
                "same name. Runs nothing.",
    "path_add": "Prepends a directory to a path-like variable (for example PYTHONPATH) for this folder. Runs nothing.",
    "MANPATH_add": "Prepends a directory to MANPATH for this folder. Runs nothing.",
    "PATH_rm": "Removes PATH entries that match a pattern for this folder. Runs nothing.",
    "path_rm": "Removes entries that match a pattern from a path-like variable for this folder. Runs nothing.",
    "load_prefix": "Adds a prefix's bin, lib, include, man and pkgconfig folders to PATH, LD_LIBRARY_PATH, CPATH, "
                   "MANPATH and PKG_CONFIG_PATH for this folder. Runs nothing.",
    "watch_file": "Reloads the folder's environment when the given files change. Runs nothing.",
    "watch_dir": "Reloads the folder's environment when files in the given folder change. Runs nothing.",
    "log_status": "Prints a status message. Runs nothing else.",
    "log_error": "Prints an error message. Runs nothing else.",
    "has": "Tests whether a command is on PATH. Runs nothing.",
    "expand_path": "Prints a path as an absolute path. Runs nothing.",
    "find_up": "Prints the nearest file of that name in this folder or a parent folder. Runs nothing.",
    "user_rel_path": "Prints a path relative to the home folder. Runs nothing.",
    "env_vars_required": "Stops loading with an error if one of the named variables is unset or empty.",
    "strict_env": "Turns on bash strict mode (errexit, nounset, pipefail) for the rest of the .envrc.",
    "unstrict_env": "Turns bash strict mode off for the rest of the .envrc.",
    "on_git_branch": "Tests whether the repository is on the given branch (reads git state). Runs nothing else.",
    "direnv_layout_dir": "Prints the folder where layouts keep their files (.direnv by default).",
    "semver_search": "Finds the folder whose name best matches a version. Runs nothing.",
    "layout_python": "Creates, the first time, a Python virtual environment under .direnv/ for this folder "
                     "(python -m venv) and activates it: sets VIRTUAL_ENV and puts its bin/ first on PATH.",
    "layout_python3": "Same as layout_python with python3: creates (first time) and activates a virtual environment "
                      "under .direnv/.",
    "layout_node": "Puts the project's node_modules/.bin first on PATH. Runs nothing.",
    "layout_go": "Sets GOPATH to the layout folder and puts its bin/ on PATH. Runs nothing.",
    "layout_ruby": "Sets GEM_HOME to the layout folder and puts its bin/ on PATH. Runs nothing.",
    "layout_perl": "Sets up local::lib paths under the layout folder. Runs nothing.",
    "layout_php": "Puts vendor/bin first on PATH. Runs nothing.",
    "layout_julia": "Sets JULIA_PROJECT to this folder. Runs nothing.",
    "layout_pipenv": "Runs `pipenv --venv` (creates the project's virtual environment if missing) and activates it.",
    "layout_poetry": "Activates the project's Poetry virtual environment, creating it with poetry if missing.",
    "layout_pdm": "Activates the project's PDM environment.",
    "layout_uv": "Creates (first time) and activates the project's uv virtual environment.",
    "layout_pyenv": "Activates the given pyenv Python versions for this folder.",
    "layout_anaconda": "Activates the given conda environment for this folder.",
    "use_node": "Loads a Node.js version from the folder named in NODE_VERSIONS. Runs nothing else.",
    "use_nodenv": "Puts the given nodenv Node.js version on PATH.",
    "use_rbenv": "Runs `rbenv init` and activates the given Ruby version.",
}
# use_* functions that run repository code (shell.nix / flake shellHook): documented, but the code stays hidden
DIRENV_RUNS_REPO_CODE = {
    "use_nix": "Loads the environment of nix-shell for this folder's shell.nix / default.nix, which can run its "
               "shellHook (repository code).",
    "use_flake": "Loads the development shell of this folder's flake.nix, which can run its shellHook (repository code).",
    "use_guix": "Loads a guix environment for this folder.",
}


def lookup(tool: str):
    """tool like 'direnv:PATH_add' -> description, or None."""
    if not tool.startswith("direnv:"):
        return None
    name = tool[7:]
    return DIRENV.get(name) or DIRENV_RUNS_REPO_CODE.get(name)
