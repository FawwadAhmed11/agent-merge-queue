from pathlib import Path
p = Path("site/about/index.html")
p.write_text(p.read_text().replace("About us", "About us - founded 2026"))
