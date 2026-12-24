import os
import time
from pathlib import Path

time.sleep(2)                                      # pretend the LLM is thinking
page = Path(os.environ["TASK_PATH"]) / "index.html"
page.write_text(page.read_text().replace("</html>", "<p>updated</p></html>"))