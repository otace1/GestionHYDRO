"""Validated, shared print branding for PDF jobs and web requests."""

import base64
import html as html_module
import re
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlparse

from django.conf import settings

from .models import CertificatePrintSettings, DocumentPrintProfile


LOGO_FILENAMES = {'occ.png', 'logo_occ_new.png'}
_IMG_TAG = re.compile(r'<img\b[^>]*>', re.IGNORECASE)
_SRC = re.compile(r'\bsrc\s*=\s*(?:"([^"]*)"|\'([^\']*)\'|([^\s>]+))', re.IGNORECASE)

# Template names used by live PDF generation paths in enreg, shydro, entrepot,
# labo and ads. Old copies kept in templates/ are intentionally not listed.
ACTIVE_PRINT_TEMPLATES = {
    'certificates/certificate.html': 'Certificat de laboratoire',
    'rapportechantillonage.html': 'Rapport Hydro · échantillonnage',
    'rapport.html': 'Rapport Hydro · inspection',
    'entrepot/rapportechantillonage.html': 'Rapport entrepôt · échantillonnage',
    'entrepot/rapport.html': 'Rapport entrepôt · inspection',
    'documents/rapportInspection.html': 'Rapport d’inspection (administration)',
    'report/act.html': 'Attestation de codification',
    'report/impression_report.html': 'Rapport des impressions',
    **{f'report/{product}report.html': f'Rapport laboratoire · {product.upper()}'
       for product in ('gasoil', 'mogas', 'jeta1', 'petrole')},
    **{f'report/rapportvalide/{product}report.html': f'Rapport validé · {product.upper()}'
       for product in ('gasoil', 'mogas', 'jeta1', 'petrole')},
    **{f'report/encodage/{product}report.html': f'Rapport d’encodage · {product.upper()}'
       for product in ('gasoil', 'mogas', 'jeta1', 'petrole')},
}


@lru_cache(maxsize=1)
def printable_templates():
    """Only currently generated PDF templates can be configured."""
    return frozenset(ACTIVE_PRINT_TEMPLATES)


def get_print_settings():
    return CertificatePrintSettings.objects.filter(pk=1).first() or CertificatePrintSettings()


def get_print_profile(template_name):
    if template_name not in printable_templates():
        return None
    return DocumentPrintProfile.objects.filter(template_name=template_name).first()


@lru_cache(maxsize=1)
def _default_logo_bytes():
    content = (Path(settings.BASE_DIR) / 'media' / 'Logo_occ_new.png').read_bytes()
    if not content.startswith(b'\x89PNG\r\n\x1a\n'):
        raise ValueError('Le logo OCC du système est invalide.')
    return content, 'image/png'


def logo_bytes(print_settings):
    if not print_settings.show_logo:
        return None
    if print_settings.logo:
        try:
            with print_settings.logo.open('rb') as uploaded:
                content = uploaded.read(2 * 1024 * 1024 + 1)
            if len(content) <= 2 * 1024 * 1024:
                if content.startswith(b'\x89PNG\r\n\x1a\n'):
                    return content, 'image/png'
                if content.startswith(b'\xff\xd8\xff'):
                    return content, 'image/jpeg'
        except (OSError, ValueError):
            pass
    return _default_logo_bytes()


def logo_data_uri(print_settings):
    logo = logo_bytes(print_settings)
    if logo is None:
        return ''
    content, mime = logo
    return f'data:{mime};base64,{base64.b64encode(content).decode("ascii")}'


def is_occ_logo_url(url):
    return Path(urlparse(url).path).name.lower() in LOGO_FILENAMES


def _replace_text_start(markup, old, new):
    if not old or old == new:
        return markup
    # Only replace the beginning of an HTML text node, never attributes or URLs.
    pattern = re.compile(r'(?<=>)(\s*)' + re.escape(old), re.IGNORECASE)
    return pattern.sub(lambda match: match.group(1) + html_module.escape(new), markup)


def format_pdf_html(markup, print_settings, profile=None):
    def format_logo_tag(match):
        tag = match.group(0)
        source = _SRC.search(tag)
        if not source or not is_occ_logo_url(next(v for v in source.groups() if v is not None)):
            return tag
        if not print_settings.show_logo:
            return ''
        width = max(40, min(140, int(print_settings.logo_width_px)))
        sizing = f'width:{width}px!important;height:auto!important;'
        style = re.search(r'\bstyle\s*=\s*(["\'])(.*?)\1', tag, re.IGNORECASE)
        if style:
            return tag[:style.start(2)] + style.group(2) + ';' + sizing + tag[style.end(2):]
        ending = '/>' if tag.endswith('/>') else '>'
        return tag[:-len(ending)] + f' style="{sizing}"{ending}'

    markup = _IMG_TAG.sub(format_logo_tag, markup)

    for original, replacement in (
        ('REPUBLIQUE DEMOCRATIQUE DU CONGO', print_settings.country_name),
        ('République Démocratique du Congo', print_settings.country_name),
        ('OFFICE CONGOLAIS DE CONTROLE', print_settings.issuer_name),
    ):
        markup = _replace_text_start(markup, original, replacement)

    if profile and profile.original_title and profile.printed_title:
        markup = _replace_text_start(markup, profile.original_title, profile.printed_title)

    page_size = profile.page_size if profile and profile.page_size else (
        print_settings.page_size if print_settings.apply_page_format_to_all else None
    )
    margin = profile.page_margin_mm if profile and profile.page_margin_mm is not None else (
        print_settings.page_margin_mm if print_settings.apply_page_format_to_all else None
    )
    if page_size or margin is not None:
        rule = '@page {'
        if page_size:
            rule += f' size: {page_size};'
        if margin is not None:
            rule += f' margin: {margin}mm;'
        rule += ' }'
        style = f'<style>{rule}</style>'
        markup, replacements = re.subn(r'</head\s*>', lambda match: style + match.group(0),
                                       markup, count=1, flags=re.IGNORECASE)
        if not replacements:
            markup = style + markup
    return markup
