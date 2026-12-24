#!/usr/bin/env bash
set -euo pipefail
DEMO="${1:-../demo-site}"            # where to create it (default: next to this project)
rm -rf "$(dirname "$DEMO")/workspaces"
rm -rf "$DEMO" && mkdir -p "$DEMO" && cd "$DEMO"
git init -q -b main

mkdir -p site/pricing site/about tests
for i in 1 2 3 4 5; do
  mkdir -p site/page-$i
  echo "<html><title>Page $i</title><h1>Page $i</h1></html>" > site/page-$i/index.html
done
echo '<html><title>Pricing</title><h1>Plans</h1></html>' > site/pricing/index.html
echo '<html><title>About</title><h1>About us</h1></html>'  > site/about/index.html

cat > tests/test_pages.py <<'EOF'
import pathlib
def test_every_page_has_title():
    for page in pathlib.Path("site").rglob("index.html"):
        assert "<title>" in page.read_text(), f"{page} missing <title>"
EOF

git add -A && git -c user.name=demo -c user.email=demo@local commit -qm "initial site"
git config gc.auto 0                  # no surprise cleanup mid-merge
echo "demo repo ready at $DEMO"