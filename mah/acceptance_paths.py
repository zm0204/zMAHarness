"""List the project files an acceptance command would run, before the author sees the card.

The acceptance copy contains only the files named on the card, so discovery can be worked out from that
list alone. Nothing from the project is imported or executed here.
"""
import argparse
import configparser
from fnmatch import fnmatchcase
import posixpath
import re
import shlex
import tomllib
import unicodedata

from .ledger import LedgerError

_RUNNERS = ("pytest", "unittest", "py.test")
_MODULE = re.compile(r"[_a-z]\w*\.py")
_PYTEST_FILES = ["test_*.py", "*_test.py"]
_PYTEST_SKIPS = ["*.egg", ".*", "_darcs", "build", "cvs", "dist", "node_modules", "venv", "{arch}"]
# In pytest's own order of preference. Each may choose the files, or change what a pass means.
_PYTEST_CONFIGS = ("pytest.toml", ".pytest.toml", "pytest.ini", ".pytest.ini", "pyproject.toml", "tox.ini", "setup.cfg")
_PYTEST_VALUES = {"-k", "-m", "-W", "-r", "-n", "--tb", "--maxfail", "--rootdir", "--confcutdir", "--basetemp",
                  "--deselect", "--ignore-glob", "--durations", "--durations-min", "--color", "--import-mode",
                  "--junitxml", "--junit-xml", "--junit-prefix", "--capture", "--show-capture", "--verbosity",
                  "--log-level", "--log-file", "--timeout", "--cov-report", "-c", "--config-file", "-p", "-o",
                  "--override-ini", "--ignore", "--doctest-glob"}

# Any other option followed by a bare word is ambiguous: the word may be its value or a test path.
_PYTEST_FLAGS = re.compile("-[vqsxl]+|-[rWnkm].+|--(?:verbose|quiet|exitfirst|strict|strict-markers|strict-config|lf|"
                           "last-failed|ff|failed-first|nf|new-first|sw|stepwise|showlocals|no-header|no-summary|"
                           "disable-warnings|disable-pytest-warnings|doctest-modules|noconftest|cache-clear|full-trace|"
                           "runxfail|continue-on-collection-errors)")


class _Unknown(Exception):
    """The command is valid, but the files it runs cannot be named from the card."""


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise _Unknown


def _key(path):
    return unicodedata.normalize("NFC", posixpath.normpath(path.replace("\\", "/")).casefold())


def _parent(path):
    return posixpath.dirname(path) or "."


def _command(argv):
    """Separate the executable and module from the runner's arguments or the script."""
    executable, *args = argv
    programs = [executable]
    module = posixpath.basename(_key(executable)).removesuffix(".exe")
    if module not in _RUNNERS:
        options = iter(args)
        for arg in options:
            if arg in ("-X", "-W", "--check-hash-based-pycs"):
                next(options, None)
            elif arg == "-c":
                return programs, [], None
            elif arg == "-m":
                module = next(options, "")
                stem = module.replace(".", "/")
                programs.extend([stem + ".py", stem + "/__main__.py"])
                args = list(options)
                break
            elif not arg.startswith("-"):
                return programs, [arg], None
        if module not in _RUNNERS:
            return programs, [], None
    return programs, args, module


def _module_paths(name):
    # Dotted suffixes may name a class and method. Only file components
    # within the snapshot path limit can refer to a project module.
    parts = name[:1025].split(".")
    return ["/".join(parts[:n]) + ".py" for n in range(1, len(parts) + 1)]


def _inside(path, folder):
    return folder == "." or path == folder or path.startswith(folder + "/")


def _upward(folder):
    """The folder itself, then every folder above it up to the project root."""
    while folder != ".":
        yield folder
        folder = _parent(folder)
    yield "."


class _Project:
    def __init__(self, paths, cwd, read):
        self.names = {_key(path): path for path in paths}
        self.folders = {folder for name in self.names for folder in _upward(_parent(name))}
        self.cwd, self.read = _key(cwd), read

    def path(self, value):
        return _key(posixpath.join(self.cwd, value.replace("\\", "/")))

    def known(self, values):
        return {name for name in map(self.path, values) if name in self.names}


def _unittest_targets(project, targets):
    chosen = set()
    for target in targets:
        if target.casefold().endswith(".py"):
            found = project.known([target])
        else:
            paths = _module_paths(target)
            # Naming a package runs the tests its own __init__.py defines or loads.
            found = project.known(paths) or project.known([path[:-3] + "/__init__.py" for path in paths])
        if not found:
            raise _Unknown
        chosen |= found
    return chosen


def _discover_unittest(project, args):
    parser = _Parser(add_help=False)
    for flags in (("-v", "--verbose"), ("-q", "--quiet"), ("--locals",), ("-f", "--failfast"), ("-c", "--catch"),
                  ("-b", "--buffer")):
        parser.add_argument(*flags, action="store_true")
    parser.add_argument("-k", action="append")
    parser.add_argument("--durations")
    start, pattern, top = ".", "test*.py", None
    if args[:1] and args[0].lower() == "discover":
        parser.add_argument("-s", "--start-directory", default=start)
        parser.add_argument("-p", "--pattern", default=pattern)
        parser.add_argument("-t", "--top-level-directory")
        parser.add_argument("places", nargs="*")
        options = parser.parse_args(args[1:])
        found = [options.start_directory, options.pattern, options.top_level_directory]
        if len(options.places) > 3:
            raise _Unknown
        found[:len(options.places)] = options.places
        start, pattern, top = found
    else:
        parser.add_argument("tests", nargs="*")
        targets = parser.parse_args(args).tests
        if targets:
            return _unittest_targets(project, targets)

    folder = project.path(start)
    dotted = folder not in project.folders
    if dotted:
        # A dotted name is imported as a package, so its own __init__.py also runs.
        folder = project.path(start.replace(".", "/"))
        if folder not in project.folders:
            raise _Unknown
    chosen, pending = set(), [folder]
    if dotted or (top is not None and project.path(top) != folder):
        chosen |= {posixpath.normpath(folder + "/__init__.py")} & project.names.keys()
    while pending:
        folder = pending.pop()
        chosen.update(name for name in project.names if _parent(name) == folder
                      and _MODULE.fullmatch(posixpath.basename(name))
                      and fnmatchcase(posixpath.basename(name), pattern.casefold()))
        for child in project.folders - {"."}:
            init = child + "/__init__.py"
            if _parent(child) == folder and init in project.names:
                # Discovery imports each package and also collects tests from its __init__.py.
                chosen.add(init)
                pending.append(child)
    return chosen


def _words(value):
    return [str(item) for item in value] if isinstance(value, list) else shlex.split(str(value))


def _pytest_section(project, name):
    """The pytest settings in one file, or None when pytest would keep looking."""
    raw = project.read(project.names[name]) if project.read else None
    if raw is None:
        raise _Unknown
    base = posixpath.basename(name)
    try:
        text = raw.decode("utf-8-sig")
        if base.endswith(".toml"):
            table = tomllib.loads(text)
            if base != "pyproject.toml":
                return table.get("pytest", {})
            table = table.get("tool", {}).get("pytest")
            return None if table is None else table.get("ini_options", table)
        parser = configparser.ConfigParser(interpolation=None, strict=False)
        parser.read_string(text)
    except (configparser.Error, ValueError, AttributeError) as exc:
        raise _Unknown from exc
    section = "tool:pytest" if base == "setup.cfg" else "pytest"
    if section in parser:
        return dict(parser[section])
    return {} if base in ("pytest.ini", ".pytest.ini") else None


def _pytest_options(args):
    result = dict(targets=[], plugins=[], ignored=[], globs=[], overrides={}, config=None, doctest=False)
    options = iter(args)
    unclear = False
    for arg in options:
        if arg == "--":
            result["targets"].extend(options)
            break
        if arg.startswith("@") or arg == "--pyargs":
            raise _Unknown
        if not arg.startswith("-"):
            if unclear:
                raise _Unknown
            result["targets"].append(arg)
            continue
        name, joined, value = arg.partition("=")
        if re.fullmatch("-[cop].+", arg):
            name, joined, value = arg[:2], True, arg[2:].removeprefix("=")
        if name in _PYTEST_VALUES and not joined:
            value = next(options, "")
            unclear = False
        else:
            unclear = not joined and not _PYTEST_FLAGS.fullmatch(arg)
        if name in ("-c", "--config-file"):
            result["config"] = value
        elif name == "-p":
            result["plugins"].append(value.removeprefix("no:"))
        elif name in ("-o", "--override-ini"):
            key, _, setting = value.partition("=")
            result["overrides"][key.strip()] = setting
        elif name == "--ignore":
            result["ignored"].append(value)
        elif name == "--doctest-glob":
            result["globs"].append(value)
        elif name == "--doctest-modules":
            result["doctest"] = True
    return result


def _matches(name, pattern):
    pattern = pattern.replace("\\", "/").casefold()
    if "/" not in pattern:
        return fnmatchcase(posixpath.basename(name), pattern)
    return fnmatchcase(name, pattern) or fnmatchcase(name, "*/" + pattern)


def _pytest_settings(project, options):
    """Find the settings file as pytest does: from the common folder of its arguments upwards."""
    folders = [path if path in project.folders else _parent(path)
               for path in (project.path(t.partition("::")[0]) for t in options["targets"])] or [project.cwd]
    if any(folder == ".." or folder.startswith("../") for folder in folders):
        raise _Unknown
    if options["config"] is not None:
        used = [project.path(options["config"])]
        if used[0] not in project.names:
            raise _Unknown
    else:
        common = next(f for f in _upward(folders[0]) if all(_inside(other, f) for other in folders))
        used = [name for start in dict.fromkeys((common, *folders, project.cwd)) for folder in _upward(start)
                for name in (posixpath.normpath(folder + "/" + base) for base in _PYTEST_CONFIGS)
                if name in project.names]
    return used


def _discover_pytest(project, args, refuse):
    """Return the test files, and the hooks that can change which tests run or pass."""
    options = _pytest_options(args)
    used = _pytest_settings(project, options)
    # Never take settings from a file a participant can still edit.
    refuse(set(used), settings=True)
    settings, source = next(((found, name) for name in used
                             if (found := _pytest_section(project, name)) is not None), ({}, None))
    if "addopts" in settings:
        options = _pytest_options([*_words(settings["addopts"]), *args])
    settings = settings | options["overrides"]
    patterns = _words(settings.get("python_files", _PYTEST_FILES)) + (options["globs"] or ["test*.txt"])
    patterns += ["*.py"] if options["doctest"] else []
    skips = [skip.casefold() for skip in _words(settings.get("norecursedirs", _PYTEST_SKIPS))]
    ignored = [project.path(path) for path in options["ignored"]]
    targets = [project.path(target.partition("::")[0]) for target in options["targets"]]
    if not targets and settings.get("testpaths") and source and _parent(source) == project.cwd:
        wanted = [project.path(pattern) for pattern in _words(settings["testpaths"])]
        targets = [name for name in {*project.folders, *project.names} if any(fnmatchcase(name, w) for w in wanted)]
    chosen, roots = set(), set()
    for path in targets or [project.cwd]:
        if path in project.names:
            chosen.add(path)
            roots.add(_parent(path))
        elif path in project.folders:
            roots.add(path)
            chosen.update(
                name for name in project.names if _inside(name, path)
                and any(_matches(name, pattern) for pattern in patterns)
                and not any(fnmatchcase(part, skip) for skip in skips
                            for part in posixpath.relpath(name, path).split("/")[:-1])
                and not any(_inside(name, skipped) for skipped in ignored))
        else:
            raise _Unknown
    # A conftest.py applies to its own folder and everything below it.
    hooks = {name for name in project.names if posixpath.basename(name) == "conftest.py"
             and any(_inside(_parent(name), root) or _inside(root, _parent(name)) for root in roots)}
    for plugin in options["plugins"]:
        hooks |= project.known(_module_paths(plugin))
    return chosen, hooks


def check(plan, writable, shared, read=None, *, used=None):
    """Refuse a plan that runs a participant's file. Return the notices the author must see on the card.

    read returns the bytes of a listed project file. It is only used for read-only pytest settings.
    A set passed as used collects every listed file that the plan was found to run or read.
    """
    writes = set(map(_key, writable))
    unknown, empty = [], []
    for item in plan:
        test_id = item["test_id"]
        project = _Project([*writable, *shared], item.get("cwd_relative", "."), read)

        def refuse(names, *, settings=False):
            if used is not None:
                used.update(project.names[name] for name in names if name in project.names)
            if names & writes:
                listed = "、".join(sorted(project.names[name] for name in names & writes))
                raise LedgerError(2, f"獨立驗收 {test_id} 會用到主控或 Worker 可以修改的檔案 {listed}，"
                                     + ("它會改變測試的選取或結果" if settings else "它會被當成測試執行")
                                     + "。獨立驗收不能直接執行參與者可寫的檔案。請把測試放進共用唯讀檔案，"
                                       "要測開發中的程式，請由唯讀的測試檔去呼叫它。")

        programs, args, module = _command(item["argv"])
        started = project.known(programs)
        refuse(started)
        if module is None:
            script = project.known(args)
            refuse(script)
            if not (script if args else started):
                unknown.append(test_id)
            continue
        try:
            if module == "unittest":
                chosen, hooks = _discover_unittest(project, args), set()
            else:
                chosen, hooks = _discover_pytest(project, args, refuse)
        except (_Unknown, ValueError) as exc:
            if isinstance(exc, LedgerError):
                raise
            # One target that cannot be resolved must not hide another one that can.
            refuse(project.known(path for arg in args if not arg.startswith("-")
                                 for path in (arg.partition("::")[0], *_module_paths(arg))))
            unknown.append(test_id)
            continue
        refuse(chosen)
        refuse(hooks, settings=True)
        if not chosen:
            empty.append(test_id)
    notices = []
    if unknown:
        notices.append(f"【驗收測試來源】無法確認 {'、'.join(unknown)} 會執行哪些檔案，主控或 Worker 可能改得到。"
                       "核准前請先確認測試檔都在唯讀檔案")
    if empty:
        notices.append(f"【驗收測試來源】{'、'.join(empty)} 在卡片列出的檔案中找不到測試檔，可能沒有測到任何東西。"
                       "核准前請先核對驗收指令")
    return {"notices": notices} if notices else {}
