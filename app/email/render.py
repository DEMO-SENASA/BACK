"""Render de correos: `.html` + `.txt` por evento (la 1.ª línea del `.txt` es el asunto)."""

from pathlib import Path

from jinja2 import Environment, FileSystemLoader, select_autoescape

_env = Environment(
    loader=FileSystemLoader(Path(__file__).parent / "templates"),
    autoescape=select_autoescape(["html"]),  # el HTML siempre escapado; el texto plano no
    trim_blocks=False,
    keep_trailing_newline=False,
)


def render(template: str, context: dict) -> tuple[str, str, str]:
    """Devuelve (asunto, html, texto) de la plantilla `template`."""
    text_full = _env.get_template(f"{template}.txt").render(**context).strip()
    subject, _, text = text_full.partition("\n")
    subject = subject.strip()
    html = _env.get_template(f"{template}.html").render(subject=subject, **context)
    return subject, html, text.strip() + "\n"
