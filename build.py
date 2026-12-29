"""Builds the single deliverable file:  python3 build.py  ->  index.html (logo inlined)."""
import base64, pathlib
root = pathlib.Path(__file__).parent
logo = "data:image/png;base64," + base64.b64encode((root / "src" / "logo.png").read_bytes()).decode()
import json
playground = json.dumps((root / "src" / "playground.html").read_text()).replace("</", "<\\/")
fire = json.dumps((root / "src" / "fire-detection.html").read_text()).replace("</", "<\\/")
html = (root / "src" / "index.template.html").read_text().replace("__LOGO__", logo).replace("__PLAYGROUND__", playground).replace("__FIREDETECT__", fire)
(root / "index.html").write_text(html)
print(f"index.html written ({len(html) / 1024:.0f} KB)")
