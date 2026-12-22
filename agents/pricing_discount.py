from pathlib import Path

plans = Path("site/pricing/index.html").resolve()


text = plans.read_text()
text = text.replace("Plans", "Plans - 20")
plans.write_text(text)




