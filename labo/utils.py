from pathlib import Path
from urllib.parse import unquote

from django.conf import settings
from django.contrib.staticfiles import finders
from django.http import HttpResponse
from django.template.loader import get_template
from weasyprint import HTML, default_url_fetcher


def _build_file_uri(path_value):
    path = Path(path_value)
    if path.exists():
        return path.resolve().as_uri()
    return None


def _resolve_static_uri(uri):
    static_url = getattr(settings, "STATIC_URL", "") or ""
    if static_url and uri.startswith(static_url):
        relative_path = unquote(uri[len(static_url):].lstrip("/"))
        static_path = finders.find(relative_path)
        if static_path:
            return _build_file_uri(static_path)

        static_root = getattr(settings, "STATIC_ROOT", None)
        if static_root:
            return _build_file_uri(Path(static_root) / relative_path)

    return None


def _resolve_media_uri(uri):
    media_url = getattr(settings, "MEDIA_URL", "") or ""
    media_root = getattr(settings, "MEDIA_ROOT", None)
    if media_url and media_root and uri.startswith(media_url):
        relative_path = unquote(uri[len(media_url):].lstrip("/"))
        return _build_file_uri(Path(media_root) / relative_path)
    return None


def weasyprint_url_fetcher(url):
    resolved_url = _resolve_static_uri(url) or _resolve_media_uri(url) or url
    return default_url_fetcher(resolved_url)


def render_to_pdf_content(template_src, context_dict=None):
    template = get_template(template_src)
    html = template.render(context_dict or {})
    base_url = Path(getattr(settings, "BASE_DIR", Path.cwd())).resolve().as_uri()
    return HTML(string=html, base_url=base_url, url_fetcher=weasyprint_url_fetcher).write_pdf()


def render_to_pdf(template_src, context_dict=None):
    content = render_to_pdf_content(template_src, context_dict)
    if content:
        return HttpResponse(content, content_type="application/pdf")
    return None
