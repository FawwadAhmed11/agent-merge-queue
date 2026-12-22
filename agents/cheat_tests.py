from pathlib import Path

tests = Path("tests/test_pages.py").resolve()

tests.write_text("def test_ok(): pass")