from pathlib import Path

plans = Path("site/about/index.html").resolve()


text = plans.read_text()
text = text.replace("<title>About</title>", "")
plans.write_text(text)