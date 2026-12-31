import base64
from functools import lru_cache
from io import BytesIO
from pathlib import Path

from pypdf import PdfReader, PdfWriter
from reportlab.pdfbase.pdfmetrics import stringWidth
from reportlab.pdfgen import canvas

from django.conf import settings
from django.http import HttpResponse
from django.utils import timezone

from accounts.models import AffectationLaboratoire, ListeLaboratoire
from app_settings.document_print import get_print_settings, logo_data_uri
from enreg.certificate_verification import (
    build_certificate_qr_data_uri,
    ensure_certificate_verification_token,
    get_certificate_verification_url,
)
from enreg.models import Cargaison, ImpressionResultat, Produit, ResultatAnalyse
from labo.utils import render_to_pdf_content


CERTIFICATE_TEMPLATE = "certificates/certificate.html"
RESULTS_SHEET_TEMPLATE = "certificates/results_sheet.html"


def _watermarked_copy(pdf_content, label):
    """Mark each report page as a copy without covering its printed content."""
    reader = PdfReader(BytesIO(pdf_content))
    writer = PdfWriter()
    for page in reader.pages:
        width = float(page.mediabox.width)
        height = float(page.mediabox.height)
        overlay = BytesIO()
        watermark = canvas.Canvas(overlay, pagesize=(width, height))
        watermark.saveState()
        watermark.translate(width / 2, height / 2)
        watermark.rotate(35)
        watermark.setFillColorRGB(0.32, 0.36, 0.40)
        watermark.setFillAlpha(0.15)
        font_size = min(66, 66 * width * 0.75 / stringWidth(label, "Helvetica-Bold", 66))
        watermark.setFont("Helvetica-Bold", font_size)
        watermark.drawCentredString(0, -font_size / 3, label)
        watermark.restoreState()
        watermark.save()
        overlay.seek(0)
        page.merge_page(PdfReader(overlay).pages[0], over=False)
        writer.add_page(page)
    output = BytesIO()
    writer.write(output)
    return output.getvalue()


@lru_cache(maxsize=1)
def _occ_logo_data_uri():
    """Embed the tracked logo; PDF workers must not depend on a public asset URL."""
    content = (Path(settings.BASE_DIR) / 'media' / 'Logo_occ_new.png').read_bytes()
    if not content.startswith(b'\x89PNG\r\n\x1a\n'):
        raise ValueError('Le logo OCC du certificat est invalide.')
    return 'data:image/png;base64,' + base64.b64encode(content).decode('ascii')


FIELD_MAPS = {
    "GASOIL": {
        "couleurastm": (8, "valeurResultatChar"),
        "aciditetotal": (1, "valeurResultat"),
        "soufre": (34, "valeurResultat"),
        "massevolumique": (21, "valeurResultat"),
        "massevolumique15": (20, "valeurResultat"),
        "distillation": (100, "valeurResultat"),
        "distillation10": (11, "valeurResultat"),
        "distillation20": (12, "valeurResultat"),
        "distillation50": (13, "valeurResultat"),
        "distillation90": (15, "valeurResultat"),
        "pointinitial": (30, "valeurResultat"),
        "pointfinal": (29, "valeurResultat"),
        "pointeclair": (25, "valeurResultat"),
        "viscosite": (38, "valeurResultat"),
        "pointecoulement": (26, "valeurResultat"),
        "teneureau": (35, "valeurResultat"),
        "sediment": (32, "valeurResultat"),
        "indicecetane": (19, "valeurResultat"),
        "recuperation362": (10, "valeurResultat"),
        "cendre": (3, "valeurResultat"),
    },
    "MOGAS": {
        "aspect": (2, "valeurResultatChar"),
        "odeur": (22, "valeurResultatChar"),
        "couleursaybolt": (8, "valeurResultatChar"),
        "soufre": (34, "valeurResultat"),
        "distillation": (100, "valeurResultat"),
        "pointfinal": (29, "valeurResultat"),
        "residu": (31, "valeurResultat"),
        "pourcent10": (11, "valeurResultat"),
        "pourcent20": (12, "valeurResultat"),
        "pourcent50": (13, "valeurResultat"),
        "pourcent70": (14, "valeurResultat"),
        "pourcent90": (15, "valeurResultat"),
        "tensionvapeur": (36, "valeurResultat"),
        "difftemperature": (9, "valeurResultat"),
        "plomb": (24, "valeurResultat"),
        "indiceoctane": (18, "valeurResultat"),
        "massevolumique15": (20, "valeurResultat"),
    },
    "JET A1": {
        "aspect": (2, "valeurResultatChar"),
        "couleursaybolt": (8, "valeurResultatChar"),
        "aciditetotal": (1, "valeurResultat"),
        "soufre": (34, "valeurResultat"),
        "soufremercaptan": (33, "valeurResultat"),
        "docteurtest": (16, "valeurResultat"),
        "distillation": (100, "valeurResultat"),
        "pointinitial": (30, "valeurResultat"),
        "pointfinal": (29, "valeurResultat"),
        "pointfumee": (28, "valeurResultat"),
        "pointeclair": (25, "valeurResultat"),
        "freezingpoint": (17, "valeurResultat"),
        "residu": (31, "valeurResultat"),
        "perte": (23, "valeurResultat"),
        "massevolumique15": (20, "valeurResultat"),
        "viscosite": (37, "valeurResultat"),
        "pointinflammabilite": (27, "valeurResultat"),
        "teneureau": (35, "valeurResultat"),
        "conductivite": (4, "valeurResultat"),
        "vol10": (11, "valeurResultat"),
        "vol20": (12, "valeurResultat"),
        "vol30": (100, "valeurResultat"),
        "vol40": (100, "valeurResultat"),
        "vol50": (13, "valeurResultat"),
        "vol60": (100, "valeurResultat"),
        "vol70": (14, "valeurResultat"),
        "vol80": (100, "valeurResultat"),
        "vol90": (15, "valeurResultat"),
    },
    "PETROLE LAMPANT": {
        "aspect": (2, "valeurResultatChar"),
        "couleursaybolt": (8, "valeurResultatChar"),
        "aciditetotal": (1, "valeurResultat"),
        "soufre": (34, "valeurResultat"),
        "soufremercaptan": (33, "valeurResultat"),
        "docteurtest": (16, "valeurResultat"),
        "distillation": (100, "valeurResultat"),
        "pointinitial": (30, "valeurResultat"),
        "pointfinal": (29, "valeurResultat"),
        "pointfumee": (28, "valeurResultat"),
        "pointeclair": (25, "valeurResultat"),
        "freezingpoint": (17, "valeurResultat"),
        "residu": (31, "valeurResultat"),
        "perte": (23, "valeurResultat"),
        "massevolumique15": (20, "valeurResultat"),
        "viscosite": (37, "valeurResultat"),
        "pointinflammabilite": (27, "valeurResultat"),
        "teneureau": (35, "valeurResultat"),
        "conductivite": (4, "valeurResultat"),
        "vol10": (11, "valeurResultat"),
        "vol20": (12, "valeurResultat"),
        "vol30": (100, "valeurResultat"),
        "vol40": (100, "valeurResultat"),
        "vol50": (13, "valeurResultat"),
        "vol60": (44, "valeurResultat"),
        "vol70": (100, "valeurResultat"),
        "vol80": (100, "valeurResultat"),
        "vol90": (15, "valeurResultat"),
    },
}


CORROSION_PARAM_BY_PRODUCT = {
    "GASOIL": 6,
    "MOGAS": 7,
    "JET A1": 5,
    "PETROLE LAMPANT": 5,
}


PRODUCT_LAYOUTS = {
    "GASOIL": {
        "body_font_size": "7.2px",
        "line_height": "1.3",
        "analysis_header_font_size": "8.5px",
        "analysis_font_size": "8.5px",
        "analysis_label_width": "30%",
        "analysis_requirement_width": "20%",
        "analysis_result_width": "20%",
        "analysis_method_width": "30%",
    },
    "MOGAS": {
        "body_font_size": "7.2px",
        "line_height": "1.3",
        "analysis_header_font_size": "9px",
        "analysis_font_size": "9px",
        "analysis_label_width": "40%",
        "analysis_requirement_width": "20%",
        "analysis_result_width": "20%",
        "analysis_method_width": "20%",
    },
    "JET A1": {
        "body_font_size": "7.1px",
        "line_height": "1.3",
        "analysis_header_font_size": "9.5px",
        "analysis_font_size": "9.5px",
        "analysis_label_width": "30%",
        "analysis_requirement_width": "20%",
        "analysis_result_width": "20%",
        "analysis_method_width": "30%",
    },
    "PETROLE LAMPANT": {
        "body_font_size": "7.1px",
        "line_height": "1.3",
        "analysis_header_font_size": "9.5px",
        "analysis_font_size": "9.5px",
        "analysis_label_width": "30%",
        "analysis_requirement_width": "20%",
        "analysis_result_width": "20%",
        "analysis_method_width": "30%",
    },
}


ANALYSIS_DEFINITIONS = {
    "GASOIL": [
        {"type": "section", "label": "ORGANOLEPTIQUES", "no_border_bottom": True},
        {"label": "Couleur", "requirement": "", "result_key": "couleurastm", "method": "ASTM D1500", "no_border_top": True},
        {"type": "section", "label": "COMPOSITION", "no_border_bottom": True},
        {"label": "Acidité totale mg KOH/g", "requirement": "0,5 Max", "result_key": "aciditetotal", "method": "ASTM D974", "no_border_top": True, "no_border_bottom": True},
        {"label": "Soufre total en % poids", "requirement": "0.05 Max", "result_key": "soufre", "method": "ASTM D4294", "no_border_top": True},
        {"type": "section", "label": "VOLATILITE", "no_border_bottom": True},
        {"label": "Masse volumique à 15°C (kg/l)", "requirement": "0,81 - 0,87", "result_key": "massevolumique15", "method": "ASTM D4250", "no_border_top": True, "no_border_bottom": True},
        {"type" : "section","label": "DISTILLATION", "requirement": "", "result_key": "", "method": "", "no_border_top": True, "no_border_bottom": True},
        {"label": "&nbsp;&nbsp;&nbsp;- Point initial(°C)", "requirement": "", "result_key": "pointinitial", "method": "ASTM D86", "no_border_bottom": True, "no_border_top": True},
        {"label": "&nbsp;&nbsp;&nbsp;- récup à 10% vol(°C)", "requirement": "Report", "result_key": "distillation10", "method": "ASTM D86", "no_border_bottom": True, "no_border_top": True},
        {"label": "&nbsp;&nbsp;&nbsp;- récup à 20% vol(°C)", "requirement": "Report", "result_key": "distillation20", "method": "ASTM D86", "no_border_bottom": True, "no_border_top": True},
        {"label": "&nbsp;&nbsp;&nbsp;- récup à 50% vol(°C)", "requirement": "Report", "result_key": "distillation50", "method": "ASTM D86", "no_border_bottom": True, "no_border_top": True},
        {"label": "&nbsp;&nbsp;&nbsp;- récup à 90% vol(°C)", "requirement": "Report", "result_key": "distillation90", "method": "ASTM D86", "no_border_bottom": True, "no_border_top": True},
        {"label": "&nbsp;&nbsp;&nbsp;- récup % vol à 362°C", "requirement": "90 min", "result_key": "recuperation362", "method": "ASTM D86", "no_border_bottom": True, "no_border_top": True},
        {"label": "&nbsp;&nbsp;&nbsp;- Point final °C", "requirement": "", "result_key": "pointfinal", "method": "ASTM D86", "no_border_top": True},
        {"label": "Point d'éclair (Pensky. M. en v.c)", "requirement": "60 min", "result_key": "pointeclair", "method": "ASTM D93"},
        {"type": "section", "label": "FLUIDITE", "no_border_bottom": True},
        {"label": "Viscosité cinématique à 40°C (Cst)", "requirement": "2,0 - 6,0", "result_key": "viscosite", "method": "ASTM D445", "no_border_top": True, "no_border_bottom": True},
        {"label": "Point d'écoulement °C", "requirement": "+5 Max", "result_key": "pointecoulement", "method": "ASTM D97", "no_border_top": True},
        {"type": "section", "label": "CONTAMINANTS", "no_border_bottom": True},
        {"label": "Teneur en eau % (v/v)", "requirement": "0.05Max", "result_key": "teneureau", "method": "ASTM D95", "no_border_top": True, "no_border_bottom": True},
        {"label": "Sédiments par extraction % poids", "requirement": "0.01Max", "result_key": "sediment", "method": "ASTM D473", "no_border_top": True},
        {"type": "section", "label": "COMBUSTION", "no_border_bottom": True},
        {"label": "Corrosion sur lamme de Cu (3h à 100°C)", "requirement": "1 b Max", "result_key": "corrosion_display", "method": "ASTM D130", "font_size": "8px", "no_border_top": True, "no_border_bottom": True},
        {"label": "Indice de cétane calculé", "requirement": "47 min", "result_key": "indicecetane", "method": "ASTM D976", "no_border_top": True},
        {"label": "Cendres%(m/m)", "requirement": "0.01Max", "result_key": "cendre", "method": "ASTM D482"},
    ],
    "MOGAS": [
        {"type": "section", "label": "ORGANOLEPTIQUES"},
        {"label": "- Aspect", "requirement": "Claire et limpide", "result_key": "aspect", "method": "VISUELLE"},
        {"label": "- Odeur", "requirement": "Marchande", "result_key": "odeur", "method": "VISUELLE"},
        {"label": "- Couleur", "requirement": "Rouge", "result_key": "couleursaybolt", "method": "VISUELLE"},
        {"type": "section", "label": "COMPOSITION"},
        {"label": "Soufre total en %", "requirement": "0,15 Max", "result_key": "soufre", "method": "ASTM D1266"},
        {"type": "section", "label": "VOLATILITE"},
        {"label": "Masse volumique à 15°C en Kg/m<sup>3</sup>", "requirement": "0,710-0,790", "result_key": "massevolumique15", "method": "ASTM D4250"},
        {"type": "section", "label": "DISTILLATION", "requirement": "", "result_key": "distillation", "method": ""},
        {"label": "- 10% évaporé °C", "requirement": "70 Max", "result_key": "pourcent10", "method": "ASTM D 86"},
        {"label": "- 20% évaporé °C", "requirement": "", "result_key": "pourcent20", "method": "ASTM D 86"},
        {"label": "- 50% évaporé °C", "requirement": "105,0 Max", "result_key": "pourcent50", "method": "ASTM D 86"},
        {"label": "- 70% évaporé °C", "requirement": "", "result_key": "pourcent70", "method": "ASTM D 86"},
        {"label": "- 90% évaporé °C", "requirement": "180,0 Max", "result_key": "pourcent90", "method": "ASTM D 86"},
        {"label": "- Point final à °C", "requirement": "215,0 Max", "result_key": "pointfinal", "method": "ASTM D 86"},
        {"label": "-Diff. Température évaporé (20%-10% en °C)", "requirement": "(20-10%) min 8", "result_key": "difftemperature", "method": "ASTM D 86"},
        {"label": "- Résidu en % vol.", "requirement": "2,0 Max", "result_key": "residu", "method": "ASTM D 86"},
        {"label": "Tension en vapeur Reid à 37,3 °C en Kpa", "requirement": "63,0 Max", "result_key": "tensionvapeur", "method": "ASTM D323"},
        {"type": "section", "label": "CONTAMINANTS"},
        {"label": "Corrosion de cuivre (3h à 50°C)", "requirement": "1 max", "result_key": "corrosion_display", "method": "ASTM D130"},
        {"type": "section", "label": "COMBUSTION"},
        {"label": "Indice d'Octane Recherche (RON)", "requirement": "91 min", "result_key": "indiceoctane", "method": "ASTM D2699"},
        {"type": "section", "label": "ADDITIFS"},
        {"label": "Plomb g/l", "requirement": "Indétectable", "result_key": "plomb", "method": "ASTM D5059"},
    ],
    "JET A1": [
        {"label": "Aspect", "requirement": "Claire et limpide", "result_key": "aspect", "method": "VISUELLE"},
        {"label": "Couleur", "requirement": "Report", "result_key": "couleursaybolt", "method": "ASTM D156"},
        {"label": "Acidité totale mg KOH/g", "requirement": "0,015 Max", "result_key": "aciditetotal", "method": "ASTM D 3242"},
        {"label": "Soufre total % poids", "requirement": "0,30 Max", "result_key": "soufre", "method": "ASTM D 4294"},
        {"label": "- Soufre mercapan % m/m", "requirement": "0,003 Max", "result_key": "soufremercaptan", "method": "ASTM D 3227"},
        {"label": "- Docteur Test", "requirement": "Négatif", "result_key": "docteurtest", "method": "ASTM D 4952"},
        {"label": "Masse Volumique à 15°C Kg/m3", "requirement": "775-840,5", "result_key": "massevolumique15", "method": "ASTM D4052"},
        {"type": "section", "label": "DISTILLATION", "requirement": "", "result_key": "", "method": ""},
        {"label": "- Point initial °C", "requirement": "Report", "result_key": "pointinitial", "method": "ASTM D 86"},
        {"label": "- Rec. 10% Vol. °C", "requirement": "205 max", "result_key": "vol10", "method": "ASTM D 86"},
        {"label": "- Rec. 90% Vol. °C", "requirement": "Report", "result_key": "vol90", "method": "ASTM D 86"},
        {"label": "- Point final °C", "requirement": "300 Max", "result_key": "pointfinal", "method": "ASTM D 86"},
        {"label": "- Résidu % Vol.", "requirement": "1,5 Max", "result_key": "residu", "method": "ASTM D 86"},
        {"label": "- Pertes % Vol.", "requirement": "1,5 Max", "result_key": "perte", "method": "ASTM D 86"},
        {"label": "Point d'Eclair °C", "requirement": "38 Min", "result_key": "pointeclair", "method": "ASTM D 93"},
        {"label": "Viscosité cinématique à -20°C (Cst)", "requirement": "8,00 Max", "result_key": "viscosite", "method": "ASTM D 445"},
        {"label": "Freezing point °C", "requirement": "-47,00 Max", "result_key": "freezingpoint", "method": "ASTM D 2386"},
        {"label": "Point de fumée mm", "requirement": "25 min", "result_key": "pointfumee", "method": "ASTM D 1322"},
        {"label": "Corrosion de cuivre (2h à 100°C)", "requirement": "1 b Max", "result_key": "corrosion_display", "method": "ASTM D 130"},
        {"label": "Conductivité électrique", "requirement": "50min - 600max", "result_key": "conductivite", "method": "ASTM D 2624"},
    ],
    "PETROLE LAMPANT": [
        {"label": "Aspect", "requirement": "Claire et limpide", "result_key": "aspect", "method": "VISUELLE"},
        {"label": "Couleur", "requirement": "Report", "result_key": "couleursaybolt", "method": "ASTM D156"},
        {"label": "Acidité totale mg KOH/g", "requirement": "0,015 Max", "result_key": "aciditetotal", "method": "ASTM D 3242"},
        {"label": "Soufre total % poids", "requirement": "0,30 Max", "result_key": "soufre", "method": "ASTM D 4294"},
        {"label": "- Soufre mercapan % m/m", "requirement": "0,003 Max", "result_key": "soufremercaptan", "method": "ASTM D 3227"},
        {"label": "- Docteur Test", "requirement": "Négatif", "result_key": "docteurtest", "method": "ASTM D 4952"},
        {"label": "Masse Volumique à 15°C Kg/m3", "requirement": "0,775-0,8405", "result_key": "massevolumique15", "method": "ASTM D4052"},
        {"type": "section", "label": "DISTILLATION", "requirement": "", "result_key": "", "method": ""},
        {"label": "- Point initial °C", "requirement": "Report", "result_key": "pointinitial", "method": "ASTM D 86"},
        {"label": "- Rec. 10% Vol. °C", "requirement": "205 max", "result_key": "vol10", "method": "ASTM D 86"},
        {"label": "- Rec. 90% Vol. °C", "requirement": "Report", "result_key": "vol90", "method": "ASTM D 86"},
        {"label": "- Point final °C", "requirement": "300 Max", "result_key": "pointfinal", "method": "ASTM D 86"},
        {"label": "- Résidu % Vol.", "requirement": "1,5 Max", "result_key": "residu", "method": "ASTM D 86"},
        {"label": "- Pertes % Vol.", "requirement": "1,5 Max", "result_key": "perte", "method": "ASTM D 86"},
        {"label": "Point d'Eclair °C", "requirement": "38 Min", "result_key": "pointeclair", "method": "ASTM D 93"},
        {"label": "Viscosité cinématique à -20°C (Cst)", "requirement": "8,00 Max", "result_key": "viscosite", "method": "ASTM D 445"},
        {"label": "Freezing point °C", "requirement": "-47,00 Max", "result_key": "freezingpoint", "method": "ASTM D 2386"},
        {"label": "Point de fumée mm", "requirement": "25 min", "result_key": "pointfumee", "method": "ASTM D 1322"},
        {"label": "Corrosion de cuivre (2h à 100°C)", "requirement": "1 b Max", "result_key": "corrosion_display", "method": "ASTM D 130"},
        {"label": "Conductivité électrique", "requirement": "50min - 600max", "result_key": "conductivite", "method": "ASTM D 2624"},
    ],
}


def _get_product_name(cargaison):
    product_name = getattr(cargaison, "nom_produit", None)
    if product_name:
        return product_name
    product_name = Produit.objects.filter(cargaison=cargaison.idcargaison).values_list("nomproduit", flat=True).first()
    return product_name or ""


def _resolve_laboratoire_assets(ville_id, sign_gauche=None, sign_droite=None, laboratoire_data=None):
    if sign_gauche and sign_droite and laboratoire_data:
        return sign_gauche, sign_droite, laboratoire_data

    for affectation in AffectationLaboratoire.objects.filter(ville_id=ville_id).select_related("userId", "idLaboratoire"):
        if affectation.signGauche and not sign_gauche:
            sign_gauche = affectation.userId
        elif not affectation.signGauche and not sign_droite:
            sign_droite = affectation.userId
        if laboratoire_data is None:
            laboratoire_data = affectation.idLaboratoire

    return sign_gauche, sign_droite, laboratoire_data


def _resolve_province(cargaison, province=None):
    if province:
        return (province or "").upper()

    entrepot = getattr(cargaison, "entrepot", None)
    ville = getattr(entrepot, "ville", None)
    resolved = getattr(ville, "province", "") if ville else ""
    return (resolved or "").upper()


def _get_result_dict(cargaison_id):
    rows = ResultatAnalyse.objects.filter(idcargaison=cargaison_id).values(
        "idParametre_id",
        "valeurResultat",
        "valeurResultatChar",
    )
    return {row["idParametre_id"]: row for row in rows}


def _result_value(results, param_id, field_name):
    return results.get(param_id, {}).get(field_name, "")


def _build_analysis_rows(product_name, context):
    rows = []
    for definition in ANALYSIS_DEFINITIONS[product_name]:
        if definition.get("type") == "section":
            rows.append(
                {
                    "type": "section",
                    "label": definition["label"],
                    "font_size": definition.get("font_size", context["analysis_font_size"]),
                }
            )
            continue

        result_key = definition.get("result_key")
        result_value = context.get(result_key, "") if result_key else ""
        rows.append(
            {
                "type": "row",
                "label": definition["label"],
                "requirement": definition.get("requirement", ""),
                "result": result_value,
                "method": definition.get("method", ""),
                "font_size": definition.get("font_size", context["analysis_font_size"]),
                "no_border_top": definition.get("no_border_top", False),
                "no_border_bottom": definition.get("no_border_bottom", False),
            }
        )
    return rows


def _certificate_conclusion(impression_data, cargaison):
    """The printed decision must follow the validated record, not layout text."""
    decision = getattr(impression_data, 'isConforme', None)
    if decision is None:
        state = getattr(cargaison, 'conformite', None)
        if state == 'Conforme aux exigences':
            decision = True
        elif state == 'Non conforme aux exigences':
            decision = False
    if decision is True:
        return 'Conclusion : Produit conforme aux exigences des paramètres effectués'
    if decision is False:
        return 'Conclusion : Produit non conforme aux exigences des paramètres effectués'
    return 'Conclusion : décision de conformité non renseignée'


def _verification_assets(cargaison, print_settings, request=None):
    # Keep verification identity stable even if this layout hides the QR.
    ensure_certificate_verification_token(cargaison)
    if not print_settings.show_verification_qr:
        return '', ''
    url = get_certificate_verification_url(cargaison, request=request)
    return url, build_certificate_qr_data_uri(url)


def build_certificate_context(
    cargaison,
    request=None,
    province=None,
    sign_gauche=None,
    sign_droite=None,
    laboratoire_data=None,
    impression_data=None,
    date_impression_document=None,
):
    cargaison = Cargaison.objects.select_related(
        "entrepot",
        "entrepot__ville",
        "entrepot_echantillon",
        "entrepot_echantillon__laboreception",
    ).get(pk=cargaison.pk)

    document_print_settings = get_print_settings()
    certificate_verification_url, certificate_qr_data_uri = _verification_assets(
        cargaison, document_print_settings, request=request,
    )

    echantillon = cargaison.entrepot_echantillon
    laboratoire = echantillon.laboreception if echantillon else None
    product_name = _get_product_name(cargaison)
    if product_name not in ANALYSIS_DEFINITIONS:
        raise ValueError(f"Unsupported certificate product: {product_name}")

    ville_id = getattr(getattr(cargaison, "entrepot", None), "ville_id", None)
    sign_gauche, sign_droite, laboratoire_data = _resolve_laboratoire_assets(
        ville_id,
        sign_gauche=sign_gauche,
        sign_droite=sign_droite,
        laboratoire_data=laboratoire_data,
    )

    if laboratoire_data is not None and not isinstance(laboratoire_data, ListeLaboratoire):
        laboratoire_data = ListeLaboratoire.objects.filter(pk=laboratoire_data).first() or laboratoire_data

    if impression_data is None:
        impression_data = ImpressionResultat.objects.filter(idcargaison_id=cargaison.idcargaison).first()

    results = _get_result_dict(cargaison.idcargaison)
    context = {
        "cargaison": cargaison,
        "echantillon": echantillon,
        "laboratoire": laboratoire,
        "mois": laboratoire.datereceptionlabo.month if laboratoire and laboratoire.datereceptionlabo else None,
        "annee": laboratoire.datereceptionlabo.year if laboratoire and laboratoire.datereceptionlabo else None,
        "province": _resolve_province(cargaison, province=province),
        "signGauche": sign_gauche,
        "signDroite": sign_droite,
        "signGaucheSignature": getattr(sign_gauche, "signature", None) if sign_gauche else None,
        "signDroiteSignature": getattr(sign_droite, "signature", None) if sign_droite else None,
        "impressionData": impression_data,
        "laboratoireData": laboratoire_data,
        "date_resultat": cargaison.date_essais,
        "date_impression_document": date_impression_document or timezone.localdate(),
        "certificate_verification_url": certificate_verification_url,
        "certificate_qr_data_uri": certificate_qr_data_uri,
        "certificate_conclusion": _certificate_conclusion(impression_data, cargaison),
        "footer_page_margin_mm": (document_print_settings.page_margin_mm or 8) + 14,
        "occ_logo_data_uri": logo_data_uri(document_print_settings),
        "document_print_settings": document_print_settings,
        "declarant": getattr(cargaison, "declarant", None) or getattr(cargaison, "transitaire", None) or "",
    }
    
    if context["signGaucheSignature"]:
        sig = context["signGaucheSignature"]
        encoded = base64.b64encode(sig.signatureData).decode("utf-8")
        context["signGaucheSignatureUri"] = f"data:{sig.content_type};base64,{encoded}"

    if context["signDroiteSignature"]:
        sig = context["signDroiteSignature"]
        encoded = base64.b64encode(sig.signatureData).decode("utf-8")
        context["signDroiteSignatureUri"] = f"data:{sig.content_type};base64,{encoded}"
    context.update(PRODUCT_LAYOUTS[product_name])

    for key, (param_id, field_name) in FIELD_MAPS[product_name].items():
        context[key] = _result_value(results, param_id, field_name)

    corrosion_param = CORROSION_PARAM_BY_PRODUCT.get(product_name)
    corrosion_value = _result_value(results, corrosion_param, "valeurResultat") if corrosion_param else ""
    try:
        context["corrosion"] = int(corrosion_value) if corrosion_value != "" else ""
    except (TypeError, ValueError):
        context["corrosion"] = ""
    context["corrosion_display"] = f'{context["corrosion"]} b' if context["corrosion"] != "" else ""
    context["analysis_rows"] = _build_analysis_rows(product_name, context)

    return CERTIFICATE_TEMPLATE, context, product_name


def render_certificate_pdf_content(
    cargaison,
    request=None,
    province=None,
    sign_gauche=None,
    sign_droite=None,
    laboratoire_data=None,
    impression_data=None,
    date_impression_document=None,
):
    template, context, product_name = build_certificate_context(
        cargaison=cargaison,
        request=request,
        province=province,
        sign_gauche=sign_gauche,
        sign_droite=sign_droite,
        laboratoire_data=laboratoire_data,
        impression_data=impression_data,
        date_impression_document=date_impression_document,
    )
    certificate_pdf = render_to_pdf_content(template, context)
    print_settings = context["document_print_settings"]
    copy_count = print_settings.report_copy_count
    if copy_count == 1 and not print_settings.show_results_sheet:
        return certificate_pdf, product_name

    writer = PdfWriter()
    writer.append(BytesIO(certificate_pdf))
    if copy_count > 1:
        watermark_text = (print_settings.copy_watermark_text or '').strip()
        watermarked_pdf = (
            _watermarked_copy(certificate_pdf, watermark_text)
            if print_settings.show_copy_watermark and watermark_text else certificate_pdf
        )
        for _ in range(copy_count - 1):
            writer.append(BytesIO(watermarked_pdf))
    if print_settings.show_results_sheet:
        results_sheet_pdf = render_to_pdf_content(RESULTS_SHEET_TEMPLATE, context)
        writer.append(BytesIO(results_sheet_pdf))
    output = BytesIO()
    writer.write(output)
    return output.getvalue(), product_name


def render_certificate_pdf_response(**kwargs):
    pdf_content, _product_name = render_certificate_pdf_content(**kwargs)
    return HttpResponse(pdf_content, content_type="application/pdf")


def render_certificate_pdf_base64(**kwargs):
    pdf_content, product_name = render_certificate_pdf_content(**kwargs)
    return base64.b64encode(pdf_content).decode("utf-8"), product_name
