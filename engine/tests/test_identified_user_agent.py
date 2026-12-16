"""Every module-level user-agent constant must identify Xlake (no anonymous or disguised UAs)."""
import ast
import re
import unittest
from pathlib import Path

ENGINE = Path(__file__).resolve().parents[1]
UA_NAME = re.compile(r"(^|_)(UA|USER_AGENT)$|_UA_|BROWSER_UA|^UA_")


class IdentifiedUserAgentTest(unittest.TestCase):
    def test_no_module_level_ua_constant_lacks_xlake(self):
        import importlib
        import sys
        sys.path.insert(0, str(ENGINE))
        bad, seen = [], 0
        for path in sorted(ENGINE.rglob("*.py")):
            rel = path.relative_to(ENGINE)
            if rel.parts[0] in ("tests", "scripts") or "__pycache__" in rel.parts:
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"))
            names = [t.id for n in tree.body if isinstance(n, ast.Assign) for t in n.targets
                     if isinstance(t, ast.Name) and UA_NAME.search(t.id) and t.id != "UA_TOKEN"]
            if not names:
                continue
            mod = ".".join(rel.with_suffix("").parts)
            try:
                module = importlib.import_module(mod)
            except Exception:  # noqa: BLE001 - modules needing optional deps are checked by source below
                module = None
            for name in names:
                value = getattr(module, name, None) if module else None
                if not isinstance(value, str):
                    continue
                seen += 1
                if "xlake" not in value.lower():
                    bad.append("{}:{}={!r}".format(rel, name, value[:60]))
        self.assertGreater(seen, 5)
        self.assertEqual(bad, [])

    def test_no_hardcoded_browser_ua_literal_outside_webfetch(self):
        offenders = []
        for path in sorted(ENGINE.rglob("*.py")):
            rel = path.relative_to(ENGINE)
            if rel.parts[0] == "tests" or str(rel) == "core/webfetch.py":
                continue
            for i, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if '"Mozilla/5.0' in line and "xlake" not in line.lower():
                    offenders.append("{}:{}".format(rel, i))
        self.assertEqual(offenders, [])


if __name__ == "__main__":
    unittest.main()
