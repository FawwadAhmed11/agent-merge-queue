import runpy, sys

ns = runpy.run_path("tests/test_pages.py")       # load the test file
failed = 0
for name, fn in ns.items():
    if name.startswith("test_") and callable(fn):  # every test_ function
        try:
            fn(); print("PASS", name)
        except AssertionError as e:
            print("FAIL", name, e); failed += 1
sys.exit(1 if failed else 0)                      # exit code 1 = tests failed