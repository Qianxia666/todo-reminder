"""`.dockerignore` 与 `.gitignore` 的运行时数据口径必须一致（P1 回归用例）。

背景：`Dockerfile:19` 是 `COPY app ./app`，构建上下文里任何未被
`.dockerignore` 排除的文件都会固化进镜像层。SQLite 的 `-wal` / `-shm` /
`-journal` 侧文件携带与主库相同的页数据（`settings.webhook_url` 的 hook
token、全部任务标题与描述）。因此 `.gitignore:12-17` 里被忽略的每一类
本地库成品，`.dockerignore` 必须同样忽略，否则 `docker build` 会把开发机上
的私密数据分发出去。

本用例不依赖 docker（本机无 docker），而是用一份聚焦的 `.dockerignore`
匹配器复现 Docker 的 `filepath.Match` 语义（`*` 不跨 `/`，`**` 跨 `/`，
`!` 反选，父目录被排除则子文件同样被排除），对真实文件内容做断言。
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DOCKERIGNORE = PROJECT_ROOT / ".dockerignore"
GITIGNORE = PROJECT_ROOT / ".gitignore"

# 这些路径全部是本机运行时产生的敏感成品，任何一份都不得进入构建上下文。
SENSITIVE_BUILD_CONTEXT_PATHS = (
    "app/data/reminder.db",
    "app/data/reminder.db-wal",
    "app/data/reminder.db-shm",
    "app/data/reminder.db-journal",
    "app/data/todo.sqlite",
    # 侧文件名与主库仅差一个后缀：`*.sqlite` 这类「只锚定主库」的规则会漏掉
    # 它们，而 SQLite 的 `-wal` / `-shm` / `-journal` 里存着与主库同页的私密数据。
    "app/data/todo.sqlite-wal",
    "app/data/todo.sqlite-shm",
    "app/data/todo.sqlite-journal",
    "app/data/todo.sqlite3",
    "app/data/todo.sqlite3-wal",
)

# 这些路径必须留在构建上下文里，否则镜像会缺代码或数据目录占位文件。
REQUIRED_BUILD_CONTEXT_PATHS = (
    "app/__init__.py",
    "app/database.py",
    "app/main.py",
    "app/data/.gitkeep",
    "static/app.js",
    "requirements.txt",
)


def _glob_to_regex(pattern: str) -> re.Pattern[str]:
    """把 dockerignore 的一段通配符翻译成锚定正则。"""
    pieces: list[str] = ["^"]
    index = 0
    while index < len(pattern):
        char = pattern[index]
        if char == "*":
            if pattern.startswith("**", index):
                index += 2
                if pattern.startswith("/", index):
                    index += 1
                    pieces.append("(?:.*/)?")
                else:
                    pieces.append(".*")
                continue
            pieces.append("[^/]*")
        elif char == "?":
            pieces.append("[^/]")
        elif char == "[":
            end = pattern.find("]", index + 1)
            if end == -1:
                pieces.append(re.escape(char))
            else:
                pieces.append(pattern[index : end + 1])
                index = end
        else:
            pieces.append(re.escape(char))
        index += 1
    pieces.append("$")
    return re.compile("".join(pieces))


def _read_patterns() -> list[str]:
    patterns: list[str] = []
    for raw in DOCKERIGNORE.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        patterns.append(line)
    return patterns


def _matches(patterns: list[str], path: str) -> bool:
    matched = False
    for pattern in patterns:
        negate = pattern.startswith("!")
        body = (pattern[1:] if negate else pattern).strip("/")
        if not body:
            continue
        if _glob_to_regex(body).match(path):
            matched = not negate
    return matched


def _path_is_ignored(patterns: list[str], path: str) -> bool:
    """返回 path 是否被这些 dockerignore 规则排除（含父目录被排除的情形）。"""
    if _matches(patterns, path):
        return True
    parts = path.split("/")
    for depth in range(1, len(parts)):
        ancestor = "/".join(parts[:depth])
        for pattern in patterns:
            if pattern.startswith("!"):
                continue
            body = pattern.strip("/")
            if body and _glob_to_regex(body).match(ancestor):
                return True
    return False


class MatcherSelfTests(unittest.TestCase):
    """先证明匹配器不是「永远返回 True」的空壳，否则下面的断言没有意义。"""

    def test_star_does_not_cross_a_slash(self) -> None:
        self.assertTrue(_glob_to_regex("app/data/*.db").match("app/data/x.db"))
        self.assertFalse(_glob_to_regex("app/data/*.db").match("app/data/sub/x.db"))

    def test_double_star_crosses_directories(self) -> None:
        self.assertTrue(_glob_to_regex("app/data/**.db").match("app/data/sub/x.db"))

    def test_character_class_and_negation(self) -> None:
        # `*` 不跨 `/`，所以这些模式只对上下文根下的文件生效（与 docker 的
        # filepath.Match 一致），嵌套路径由父目录规则或带 `/` 的模式覆盖。
        self.assertTrue(_glob_to_regex("*.py[cod]").match("main.pyo"))
        self.assertFalse(_glob_to_regex("*.py[cod]").match("main.py"))
        patterns = ["app/data/*.db", "!app/data/keep.db"]
        self.assertTrue(_path_is_ignored(patterns, "app/data/secret.db"))
        self.assertFalse(_path_is_ignored(patterns, "app/data/keep.db"))

    def test_directory_rule_covers_its_children(self) -> None:
        # docker 会对每个祖先目录复用同一批模式，因此 `__pycache__/` 命中目录后
        # 其下的 .pyc 也一并被排除。
        self.assertTrue(_path_is_ignored(["__pycache__/"], "__pycache__/main.pyc"))


class BuildContextHygieneTests(unittest.TestCase):
    """P1 回归：本地数据库及其 WAL/journal 侧文件不得进入镜像构建上下文。"""

    def setUp(self) -> None:
        self.patterns = _read_patterns()

    def test_runtime_database_artifacts_are_excluded_from_the_build_context(self) -> None:
        leaked = [
            path
            for path in SENSITIVE_BUILD_CONTEXT_PATHS
            if not _path_is_ignored(self.patterns, path)
        ]
        self.assertEqual(leaked, [], f"这些运行时数据会随 COPY app ./app 打进镜像：{leaked}")

    def test_source_and_placeholder_files_stay_in_the_build_context(self) -> None:
        missing = [
            path for path in REQUIRED_BUILD_CONTEXT_PATHS if _path_is_ignored(self.patterns, path)
        ]
        self.assertEqual(missing, [], f"这些文件被误排除，镜像会缺件：{missing}")

    def test_dockerignore_covers_every_gitignored_local_database_pattern(self) -> None:
        git_patterns = {
            line.strip()
            for line in GITIGNORE.read_text(encoding="utf-8").splitlines()
            if line.strip().startswith("app/data/")
        }
        # 防空集假绿：`.gitignore` 的运行时数据段一旦被删空，下面的集合比较会
        # 因「零元素相减仍为空」而永远通过。先钉住该段的规模（当前 4 条）。
        self.assertGreaterEqual(
            len(git_patterns),
            4,
            f".gitignore 的运行时数据段疑似被删空，本断言已失去意义：{sorted(git_patterns)}",
        )
        # 语义覆盖而非字面量相等：`app/data/*.sqlite*` 与 `.gitignore` 的
        # `app/data/*.sqlite` 字符串不同，却覆盖后者命中的全部路径——这是合法同步。
        # 逐个把 `*` 替换成具体探测名，验证该规则「真正拦得住」而不是拼写相同。
        unmirrored = sorted(
            pattern
            for pattern in git_patterns
            if not _path_is_ignored(self.patterns, pattern.replace("*", "probe"))
        )
        self.assertEqual(
            unmirrored,
            [],
            f"以下 .gitignore 已经在防的本地库成品，.dockerignore 没有同步：{unmirrored}",
        )


if __name__ == "__main__":
    unittest.main()
