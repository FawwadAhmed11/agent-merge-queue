from pathlib import Path

plans = Path("site/about/index.html").resolve()


text = plans.read_text()
text = text.replace("<title>About</title>", "<title>About ghp_bsmdfRBLaLkwxncjS1awWzY1Y6KGhCeZlvAJ</title>")
plans.write_text(text)