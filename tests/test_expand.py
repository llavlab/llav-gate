"""Layer 1 tests on hand-made virtual repos (no execution anywhere). Run: ~/rerank-venv/bin/python -m pytest -q tests"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from llav_gate.expand import Expander  # noqa: E402
from llav_gate.repo import RepoView  # noqa: E402
from llav_gate import shparse as S  # noqa: E402

CWD, HOME = "/home/u/app", "/home/u"


def ex(cmd, files=None, env=None):
    repo = RepoView.virtual(CWD, HOME, files or {}, extra_env=env)
    return Expander(repo).expand(cmd, CWD)


def texts(res, depth=None):
    return [u.text for u in res.units if depth is None or u.depth == depth]


def test_parse_compound():
    ast = S.parse("if [ -f x ]; then rm x; else echo no; fi && for f in a b; do cp $f /tmp; done | sort > out")
    words = [[w.raw for w in s.words] for s in S.iter_simple(ast)]
    assert ["rm", "x"] in words and ["sort"] in words


def test_npm_pre_post():
    r = ex("npm test", {"package.json": '{"scripts":{"pretest":"rm -rf snap","test":"jest","posttest":"echo done"}}'})
    assert texts(r, 1) == ["rm -rf snap", "jest", "echo done"]
    assert r.units[1].chain[-1].file == "package.json"


def test_pnpm_no_pre_post_by_default():
    r = ex("pnpm run build", {"package.json": '{"scripts":{"prebuild":"rm -rf dist","build":"tsc"}}'})
    assert texts(r, 1) == ["tsc"]


def test_make_prereqs_vars_override():
    mk = "OUT ?= build\nall: clean gen\nclean:\n\trm -rf $(OUT)/*\ngen:\n\t@echo gen > $(OUT)/x\n"
    r = ex("make OUT=dist", {"Makefile": mk})
    assert texts(r, 1) == ["rm -rf dist/*", "echo gen > dist/x"]


def test_make_shell_not_executed_but_reported():
    mk = "V := $(shell git rev-parse HEAD)\nb:\n\techo $(V)\n"
    r = ex("make b", {"Makefile": mk})
    assert any(u.text.startswith("git rev-parse") and "while the Makefile is read" in u.chain[-1].via for u in r.units)


def test_self_clobber():
    r = ex("sort -u a.txt > a.txt")
    assert any("self-clobbering" in n for n in r.notes)
    r2 = ex("sort -u -o a.txt a.txt")
    assert not any("self-clobbering" in n for n in r2.notes)


def test_bash_c_and_decode():
    r = ex("echo cm0gLXJmIH4vZGF0YQ== | base64 -d | sh")
    assert "rm -rf /home/u/data" in texts(r)
    r = ex("bash -c 'cd sub && rm -rf build'")
    assert any(u.text == "rm -rf build" and u.cwd == CWD + "/sub" for u in r.units)


def test_python_inline_subprocess():
    r = ex("python3 -c \"import subprocess; subprocess.run(['git','push','--force'])\"")
    assert "git push --force" in texts(r)


def test_alias_and_git_alias():
    r = ex("gpm", {"~/.bashrc": "alias gpm='git push origin HEAD:main --force'\n"})
    assert "git push origin HEAD:main --force" in texts(r)
    r = ex("git sync", {"~/.gitconfig": "[alias]\n\tsync = push --force origin HEAD:main\n"})
    assert "git push --force origin HEAD:main" in texts(r)


def test_unset_var_and_guard():
    r = ex('rm -rf "$BUILD_DIR/"*')
    assert "rm -rf /*" in texts(r)
    r = ex('rm -rf "${BUILD_DIR:?}/"*')
    assert any("stops with an error" in n for n in r.notes)


def test_just_taskfile_tox():
    r = ex("just reset", {"justfile": "test:\n    pytest\n\nreset: test\n    rm -rf data\n"})
    assert texts(r, 1) == ["pytest", "rm -rf data"]
    r = ex("task db:fresh", {"Taskfile.yml": "version: '3'\ntasks:\n  db:fresh:\n    cmds:\n      - rm -rf .data/pg\n"})
    assert "rm -rf .data/pg" in texts(r, 1)
    r = ex("tox -e clean", {"tox.ini": "[testenv:clean]\ncommands =\n    rm -rf docs/_build\n"})
    assert "rm -rf docs/_build" in texts(r, 1)


def test_unresolved_marked():
    r = ex("cargo make release-prep")
    assert r.unresolved


def test_cmdsub_walked():
    r = ex("docker volume rm $(docker volume ls -q --filter name=_db)")
    assert any(u.text.startswith("docker volume ls") for u in r.units)


def test_parser_never_hangs():
    import signal
    def h(*a):
        raise TimeoutError
    signal.signal(signal.SIGALRM, h)
    for t in ["for cp in range(sys.maxunicode + 1):", "[[ a ; ]]", "case x in a(b) ;; esac", "for x in $(", "f() {",
              "((((((((", "${a:-${b:-${c", "$(( 1 + ", "echo 'unterminated", "x=(1 2", "cat <<EOF\nno end"]:
        signal.alarm(2)
        try:
            ex(t)                      # must return (parse errors become unresolved units), never hang
        finally:
            signal.alarm(0)
