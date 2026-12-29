"""Render one standalone report. Never load chart assets over the network."""
import json

from .html import _make_env, render_html_string


def html(result, report):
    if report:
        return render_html_string(report, offline=True, audit=result)
    return _make_env().get_template("sections/audit.html.j2").render(audit=result, standalone=True)


def render(out, result, report):
    # Validate and render both representations before creating either file.
    serialized = json.dumps(result, ensure_ascii=False, indent=2)
    document = html(result, report)
    for text in (serialized, document):
        text.encode("utf-8")
    (out / "audit.json").write_text(serialized, encoding="utf-8")
    (out / "report.html").write_text(document, encoding="utf-8")
