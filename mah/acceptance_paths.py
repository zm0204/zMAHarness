"""Compare explicit acceptance commands with the proposed project file list."""
import posixpath
import unicodedata

from .ledger import LedgerError


def _key(path):
    return unicodedata.normalize("NFC", posixpath.normpath(path.replace("\\", "/")).casefold())


def _command(argv):
    """Separate the executable and module from test selectors or the script."""
    executable, *args = argv
    programs = [executable]
    module = posixpath.basename(_key(executable)).removesuffix(".exe")
    runners = ("pytest", "unittest", "py.test")
    if module not in runners:
        options = iter(args)
        for arg in options:
            if arg in ("-X", "-W", "--check-hash-based-pycs"):
                next(options, None)
            elif arg == "-c":
                return programs, [], False
            elif arg == "-m":
                module = next(options, "")
                stem = module.replace(".", "/")
                programs.extend([stem + ".py", stem + "/__main__.py"])
                args = list(options)
                break
            elif not arg.startswith("-"):
                return programs, [arg], False
        if module not in runners:
            return programs, [], False
    targets = [arg for arg in args if not arg.startswith("-")]
    if module == "unittest" and targets[:1] == ["discover"]:
        targets = []
    return programs, targets, module == "unittest"


def _paths(target, unittest):
    name = target.partition("::")[0]
    if unittest and not name.casefold().endswith(".py"):
        # Dotted suffixes may name a class and method. Only file components
        # within the snapshot path limit can refer to a project module.
        parts = name[:1025].split(".")
        for n in range(1, len(parts) + 1):
            yield "/".join(parts[:n]) + ".py"
    else:
        yield name


def check(plan, writable, shared):
    """Return display-only warnings. Never add fields to an approved plan."""
    writes, reads = set(map(_key, writable)), set(map(_key, shared))
    uncertain = []
    for item in plan:
        cwd = item.get("cwd_relative", ".")

        def resolve(paths):
            names = {_key(posixpath.join(cwd, path.replace("\\", "/"))) for path in paths}
            if names & writes:
                raise LedgerError(2, "獨立驗收不能直接執行參與者可寫的檔案。請把測試放進共用唯讀檔案，"
                                     "要測開發中的程式，請由唯讀的測試檔去呼叫它。")
            return bool(names & reads)

        programs, targets, unittest = _command(item["argv"])
        known_program = resolve(programs)
        # Check every target even when an earlier one could not be resolved.
        known = [resolve(_paths(target, unittest)) for target in targets]
        if (targets and not all(known)) or (not targets and not known_program):
            uncertain.append(item["test_id"])
    if uncertain:
        return {"warnings": ["無法判定所有驗收測試檔（" + "、".join(uncertain) + "），請確認測試檔都在唯讀範圍。"]}
    return {}
