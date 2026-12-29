"""
Direct SUNAT invoice submission via apisunat.com API.
Builds a valid UBL 2.1 JSON document (matching the apisunat platform format)
and POSTs it for electronic signing and SUNAT emission.

Key fix vs. internal POS API path: cbc:InvoiceTypeCode includes listID="0101"
(SUNAT error 3244 fires when that attribute is absent).
"""
import html
import io
import json
import logging
import re
import time
import unicodedata
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

from document_storage import store_guia

logger = logging.getLogger(__name__)

_COMPANY_RUC  = "20607960225"
_COMPANY_NAME = "NEGOCIOS MULTIPLES LICHAN S.A.C."
_COMPANY_ADDR = "AV. GUILLERMO BILLINGHURST NRO. 1089 URB. SAN JUAN ZN. D- SAN JUAN DE MIRAFLORES - LIMA - LIMA"

_APISUNAT_URL = "https://back.apisunat.com/personas/v1/sendBill"
_APISUNAT_DOC_URL = "https://back.apisunat.com/documents/{}/getById"

# Lambda runs in UTC: after 7 pm the date there is already tomorrow's
_PERU_TZ = timezone(timedelta(hours=-5))

# Informal unit label → SUNAT unitCode
_UOM_MAP = {
    "kg": "KGM", "kgs": "KGM", "kilogramo": "KGM", "kilogramos": "KGM",
    "kilos": "KGM", "kilo": "KGM",
    "und": "NIU", "unidad": "NIU", "unidades": "NIU", "un": "NIU",
    "piezas": "NIU", "pieza": "NIU", "pza": "NIU", "unid": "NIU",
    "caja": "CA", "cajas": "CA",
    "saco": "BG", "sacos": "BG", "bolsa": "BG", "bolsas": "BG",
    "litro": "LTR", "litros": "LTR", "lt": "LTR",
    "servicio": "ZZ", "servicios": "ZZ",
    "tonelada": "TNE", "toneladas": "TNE", "tn": "TNE", "ton": "TNE",
}

_CURRENCY_WORDS = {"PEN": "SOLES", "USD": "DÓLARES ESTADOUNIDENSES"}

_ONES = [
    "", "UNO", "DOS", "TRES", "CUATRO", "CINCO", "SEIS", "SIETE", "OCHO", "NUEVE",
    "DIEZ", "ONCE", "DOCE", "TRECE", "CATORCE", "QUINCE", "DIECISÉIS",
    "DIECISIETE", "DIECIOCHO", "DIECINUEVE",
]
_TENS = ["", "", "VEINTE", "TREINTA", "CUARENTA", "CINCUENTA",
         "SESENTA", "SETENTA", "OCHENTA", "NOVENTA"]
_HUNDREDS = [
    "", "CIENTO", "DOSCIENTOS", "TRESCIENTOS", "CUATROCIENTOS", "QUINIENTOS",
    "SEISCIENTOS", "SETECIENTOS", "OCHOCIENTOS", "NOVECIENTOS",
]


def _int_to_words(n: int) -> str:
    if n == 0:
        return "CERO"
    if n == 100:
        return "CIEN"
    parts = []
    if n >= 1_000_000:
        m = n // 1_000_000
        parts.append("UN MILLÓN" if m == 1 else _int_to_words(m) + " MILLONES")
        n %= 1_000_000
    if n >= 1_000:
        t = n // 1_000
        parts.append("MIL" if t == 1 else _int_to_words(t) + " MIL")
        n %= 1_000
    if n >= 100:
        parts.append(_HUNDREDS[n // 100])
        n %= 100
    if n >= 20:
        r = n % 10
        parts.append(_TENS[n // 10] + (" Y " + _ONES[r] if r else ""))
    elif n > 0:
        parts.append(_ONES[n])
    return " ".join(parts)


def amount_in_words(amount: float, currency: str) -> str:
    """Return SUNAT-formatted amount-in-words note (cbc:Note content)."""
    cents = round((amount - int(amount)) * 100)
    label = _CURRENCY_WORDS.get(currency.upper(), currency)
    return f"{_int_to_words(int(amount))} CON {cents:02d}/100 {label}"


def _uom(unit: str) -> str:
    return _UOM_MAP.get((unit or "").lower().strip(), "NIU")


def _r(v) -> float:
    return round(float(v), 2)


def build_document(
    doc_type_code: str,
    series: str,
    number: str,
    currency: str,
    customer_scheme_id: str,
    customer_doc_number: str,
    customer_name: str,
    customer_address: str,
    items: list,
    price_includes_igv: bool,
    payment_type: str = "Contado",
    issue_date: str = None,
    issue_time: str = None,
) -> dict:
    """
    Build the full apisunat payload dict for a factura (01) or boleta (03).

    items entries: {description, quantity, unit, unit_price}
    price_includes_igv: True if unit_price already contains IGV (18%).
    """
    now = datetime.now()
    issue_date = issue_date or now.strftime("%Y-%m-%d")
    issue_time = issue_time or now.strftime("%H:%M:%S")
    doc_id = f"{series}-{number}"
    currency = currency.upper()

    lines_data = []
    for idx, item in enumerate(items, 1):
        qty = float(item["quantity"])
        price = float(item["unit_price"])
        if price_includes_igv:
            unit_sin = _r(price / 1.18)
            unit_con = round(float(price), 4)
        else:
            unit_sin = _r(price)
            unit_con = round(float(price) * 1.18, 4)
        line_ext = _r(qty * unit_sin)
        line_igv = _r(line_ext * 0.18)
        lines_data.append({
            "idx": idx,
            "desc": item.get("description", "Producto"),
            "qty": qty,
            "unit": _uom(item.get("unit", "")),
            "unit_sin": unit_sin,
            "unit_con": unit_con,
            "line_ext": line_ext,
            "line_igv": line_igv,
        })

    total_base = _r(sum(l["line_ext"] for l in lines_data))
    total_igv  = _r(sum(l["line_igv"] for l in lines_data))
    total      = _r(total_base + total_igv)

    def _cur(val):
        return {"_attributes": {"currencyID": currency}, "_text": val}

    invoice_lines = []
    for ld in lines_data:
        invoice_lines.append({
            "cbc:ID": {"_text": ld["idx"]},
            "cbc:InvoicedQuantity": {
                "_attributes": {"unitCode": ld["unit"]},
                "_text": ld["qty"],
            },
            "cbc:LineExtensionAmount": _cur(ld["line_ext"]),
            "cac:PricingReference": {
                "cac:AlternativeConditionPrice": {
                    "cbc:PriceAmount": _cur(ld["unit_con"]),
                    "cbc:PriceTypeCode": {"_text": "01"},
                }
            },
            "cac:TaxTotal": {
                "cbc:TaxAmount": _cur(ld["line_igv"]),
                "cac:TaxSubtotal": [{
                    "cbc:TaxableAmount": _cur(ld["line_ext"]),
                    "cbc:TaxAmount": _cur(ld["line_igv"]),
                    "cac:TaxCategory": {
                        "cbc:Percent": {"_text": 18},
                        "cbc:TaxExemptionReasonCode": {"_text": "10"},
                        "cac:TaxScheme": {
                            "cbc:ID": {"_text": "1000"},
                            "cbc:Name": {"_text": "IGV"},
                            "cbc:TaxTypeCode": {"_text": "VAT"},
                        },
                    },
                }],
            },
            "cac:Item": {"cbc:Description": {"_text": ld["desc"]}},
            "cac:Price": {"cbc:PriceAmount": _cur(ld["unit_sin"])},
        })

    body = {
        "cbc:UBLVersionID": {"_text": "2.1"},
        "cbc:CustomizationID": {"_text": "2.0"},
        "cbc:ID": {"_text": doc_id},
        "cbc:IssueDate": {"_text": issue_date},
        "cbc:IssueTime": {"_text": issue_time},
        # listID="0101" is REQUIRED — its absence causes SUNAT error 3244
        "cbc:InvoiceTypeCode": {
            "_attributes": {"listID": "0101"},
            "_text": doc_type_code,
        },
        "cbc:Note": [{
            "_text": amount_in_words(total, currency),
            "_attributes": {"languageLocaleID": "1000"},
        }],
        "cbc:DocumentCurrencyCode": {"_text": currency},
        "cac:AccountingSupplierParty": {
            "cac:Party": {
                "cac:PartyIdentification": {
                    "cbc:ID": {"_attributes": {"schemeID": "6"}, "_text": _COMPANY_RUC}
                },
                "cac:PartyLegalEntity": {
                    "cbc:RegistrationName": {"_text": _COMPANY_NAME},
                    "cac:RegistrationAddress": {
                        "cbc:AddressTypeCode": {"_text": "0000"},
                        "cac:AddressLine": {"cbc:Line": {"_text": _COMPANY_ADDR}},
                    },
                },
            }
        },
        "cac:AccountingCustomerParty": {
            "cac:Party": {
                "cac:PartyIdentification": {
                    "cbc:ID": {
                        "_attributes": {"schemeID": customer_scheme_id},
                        "_text": customer_doc_number,
                    }
                },
                "cac:PartyLegalEntity": {
                    "cbc:RegistrationName": {"_text": customer_name.upper()},
                    "cac:RegistrationAddress": {
                        "cac:AddressLine": {"cbc:Line": {"_text": customer_address or "-"}}
                    },
                },
            }
        },
        "cac:TaxTotal": {
            "cbc:TaxAmount": _cur(total_igv),
            "cac:TaxSubtotal": [{
                "cbc:TaxableAmount": _cur(total_base),
                "cbc:TaxAmount": _cur(total_igv),
                "cac:TaxCategory": {
                    "cac:TaxScheme": {
                        "cbc:ID": {"_text": "1000"},
                        "cbc:Name": {"_text": "IGV"},
                        "cbc:TaxTypeCode": {"_text": "VAT"},
                    }
                },
            }],
        },
        "cac:LegalMonetaryTotal": {
            "cbc:LineExtensionAmount": _cur(total_base),
            "cbc:TaxInclusiveAmount": _cur(total),
            "cbc:PayableAmount": _cur(total),
        },
        "cac:PaymentTerms": [{
            "cbc:ID": {"_text": "FormaPago"},
            "cbc:PaymentMeansID": {"_text": payment_type},
        }],
        "cac:InvoiceLine": invoice_lines,
    }

    file_name = f"{_COMPANY_RUC}-{doc_type_code}-{series}-{number}"
    return {"fileName": file_name, "documentBody": body}


# ---------------------------------------------------------------------------
# Ubigeo lookup (INEI codes, "distrito|provincia|departamento" -> code)
# ---------------------------------------------------------------------------
_UBIGEO = json.loads((Path(__file__).parent / "ubigeo.json").read_text(encoding="utf-8"))

# Districts of Lima and Callao, which people write without province nor department
_METRO_DISTRICTS = {
    key.split("|")[0]: code for key, code in _UBIGEO.items()
    if code[:4] in ("1501", "0701") and code not in ("150101", "070101")
}
_METRO_DISTRICTS.update({
    "surco": "150140", "magdalena": "150120", "cercado de lima": "150101",
    "lima cercado": "150101", "san juan de lurigancho": "150132",
})


def _normalize(text: str) -> str:
    text = unicodedata.normalize("NFD", (text or "").lower())
    text = "".join(c for c in text if unicodedata.category(c) != "Mn")
    text = text.replace("prov. const. del callao", "callao")
    return re.sub(r"\s+", " ", text)


def _ubigeo(address: str) -> str:
    """
    Return the ubigeo of the district at the end of an address, or "" when it is
    not recognized. It never guesses: a wrong district is a wrong guide.
    """
    parts = [p.strip(" .") for p in re.split(r"[,\-]", _normalize(address))]
    parts = [p for p in parts if p]
    # SUNAT format: "... - ATE - LIMA - LIMA"
    if len(parts) >= 3:
        code = _UBIGEO.get("|".join(parts[-3:]))
        if code:
            return code
    # Short format: "Av. Industrial 450, Ate, Lima"
    if len(parts) > 1 and parts[-1] in ("lima", "callao"):
        parts = parts[:-1]
    return _METRO_DISTRICTS.get(parts[-1], "") if parts else ""


# ---------------------------------------------------------------------------
# Guia de Remision builder
# ---------------------------------------------------------------------------

def _driver_scheme(document: str) -> str:
    """SUNAT catalog 06: 1=DNI (8 digits), 4=carnet de extranjería (9 digits)."""
    return "4" if len(document.strip()) == 9 else "1"


def _street(address: str) -> str:
    """The address without "distrito - provincia - departamento": SUNAT prints them from the ubigeo."""
    parts = re.split(r"\s*-\s*", address.strip())
    if len(parts) > 3 and "|".join(_normalize(p).strip() for p in parts[-3:]) in _UBIGEO:
        return re.split(r"(?:\s*-[^-]*){3}$", address.strip())[0].strip()
    return address.strip()


# SUNAT catalog 20: reasons the company uses
GUIA_REASONS = {
    "01": "Venta",
    "02": "Compra",
    "04": "Traslado entre locales de la empresa",
    "07": "Recojo de bienes transformados",
}
# In these the goods come to the company itself, so SUNAT asks for it as receiver
GUIA_OWN_RECEIVER_REASONS = ("02", "04", "07")
GUIA_SUPPLIER_REASONS = ("02", "07")

# SUNAT catalog 61: related documents
_RELATED_DOC_NAMES = {"01": "Factura", "03": "Boleta de Venta", "09": "Guía de Remisión Remitente"}


def _party(document: str, name: str) -> dict:
    document = document.strip()
    return {
        "cac:Party": {
            "cac:PartyIdentification": {
                "cbc:ID": {
                    "_attributes": {"schemeID": "6" if len(document) == 11 else "1"},
                    "_text": document,
                }
            },
            "cac:PartyLegalEntity": {"cbc:RegistrationName": {"_text": name.upper()}},
        }
    }


def _guia_address(ubigeo: str, address: str, establishment: str = None) -> dict:
    result = {"cbc:ID": {"_text": ubigeo}}
    if establishment:
        result["cbc:AddressTypeCode"] = {
            "_attributes": {
                "listID": _COMPANY_RUC,
                "listAgencyName": "PE:SUNAT",
                "listName": "Establecimientos anexos",
            },
            "_text": establishment.strip().zfill(4),
        }
    result["cac:AddressLine"] = {"cbc:Line": {"_text": _street(address)}}
    return result


def build_guia_document(
    serie: str,
    number: str,
    receiver_ruc: str,
    receiver_name: str,
    items: list,                 # [{description, quantity, unit}]
    total_weight_kg: float,
    departure_address: str,
    departure_ubigeo: str,
    arrival_address: str,
    arrival_ubigeo: str,
    transport_date: str,         # YYYY-MM-DD
    driver_firstname: str,
    driver_lastname: str,
    driver_dni: str,
    driver_license: str,         # licencia de conducir
    vehicle_plate: str,
    transport_mode: str = "02",  # SUNAT catalog 18: 01=público, 02=privado
    issue_date: str = None,
    issue_time: str = None,
    reason: str = "01",          # SUNAT catalog 20, see GUIA_REASONS
    supplier_ruc: str = None,    # required for reasons 02 and 07
    supplier_name: str = None,
    related_docs: list = None,   # [{type, number, issuer_ruc}], e.g. the invoice of the sale
    departure_establishment: str = None,  # required for reason 04 ("0000" = main address)
    arrival_establishment: str = None,
) -> dict:
    """Build apisunat payload for Guia de Remision Remitente (type 09)."""
    if reason not in GUIA_REASONS:
        raise ValueError(f"Motivo de traslado no soportado: {reason}")
    if reason in GUIA_OWN_RECEIVER_REASONS:
        receiver_ruc, receiver_name = _COMPANY_RUC, _COMPANY_NAME
    if reason in GUIA_SUPPLIER_REASONS and not (supplier_ruc and supplier_name):
        raise ValueError("Falta el proveedor de la guía")
    if reason == "04" and not (departure_establishment and arrival_establishment):
        raise ValueError("Falta el código de los locales de la guía")
    if not (departure_ubigeo and arrival_ubigeo):
        raise ValueError("No se reconoce el distrito de partida o de llegada")

    now = datetime.now(_PERU_TZ)
    issue_date  = issue_date  or now.strftime("%Y-%m-%d")
    issue_time  = issue_time  or now.strftime("%H:%M:%S")
    doc_id      = f"{serie}-{number}"
    file_name   = f"{_COMPANY_RUC}-09-{serie}-{number}"

    lines = []
    for idx, item in enumerate(items, 1):
        qty  = float(item["quantity"])
        unit = _uom(item.get("unit", ""))
        lines.append({
            "cbc:ID": {"_text": idx},
            "cbc:DeliveredQuantity": {
                "_attributes": {"unitCode": unit},
                "_text": qty,
            },
            "cac:OrderLineReference": {"cbc:LineID": {"_text": idx}},
            "cac:Item": {"cbc:Description": {"_text": item.get("description", "Producto")}},
        })

    body = {
        "cbc:UBLVersionID":          {"_text": "2.1"},
        "cbc:CustomizationID":       {"_text": "2.0"},
        "cbc:ID":                    {"_text": doc_id},
        "cbc:IssueDate":             {"_text": issue_date},
        "cbc:IssueTime":             {"_text": issue_time},
        "cbc:DespatchAdviceTypeCode": {"_text": "09"},
        **({"cac:AdditionalDocumentReference": [{
            "cbc:ID": {"_text": doc["number"].strip().upper()},
            "cbc:DocumentTypeCode": {
                "_attributes": {
                    "listAgencyName": "PE:SUNAT",
                    "listName": "Documento relacionado al transporte",
                    "listURI": "urn:pe:gob:sunat:cpe:see:gem:catalogos:catalogo61",
                },
                "_text": doc.get("type") or "01",
            },
            "cbc:DocumentType": {"_text": _RELATED_DOC_NAMES[doc.get("type") or "01"]},
            "cac:IssuerParty": {"cac:PartyIdentification": {
                "cbc:ID": {
                    "_attributes": {"schemeID": "6"},
                    "_text": doc.get("issuer_ruc") or _COMPANY_RUC,
                }
            }},
        } for doc in related_docs]} if related_docs else {}),
        "cac:DespatchSupplierParty": {
            "cac:Party": {
                "cac:PartyIdentification": {
                    "cbc:ID": {"_attributes": {"schemeID": "6"}, "_text": _COMPANY_RUC}
                },
                "cac:PartyLegalEntity": {
                    "cbc:RegistrationName": {"_text": _COMPANY_NAME},
                    "cac:RegistrationAddress": {
                        "cac:AddressLine": {"cbc:Line": {"_text": _COMPANY_ADDR}}
                    },
                },
            }
        },
        "cac:DeliveryCustomerParty": _party(receiver_ruc, receiver_name),
        **({"cac:SellerSupplierParty": _party(supplier_ruc, supplier_name)}
           if reason in GUIA_SUPPLIER_REASONS else {}),
        "cac:Shipment": {
            "cbc:ID":                  {"_text": "SUNAT_Envio"},
            "cbc:HandlingCode":        {"_text": reason},
            "cbc:GrossWeightMeasure":  {
                "_attributes": {"unitCode": "KGM"},
                "_text": round(float(total_weight_kg), 2),
            },
            "cac:ShipmentStage": {
                "cbc:TransportModeCode": {"_text": transport_mode},
                "cac:TransitPeriod": {
                    "cbc:StartDate": {"_text": transport_date}
                },
                "cac:DriverPerson": [{
                    "cbc:ID": {
                        "_attributes": {"schemeID": _driver_scheme(driver_dni)},
                        "_text": driver_dni.strip(),
                    },
                    "cbc:FirstName":  {"_text": driver_firstname.upper()},
                    "cbc:FamilyName": {"_text": driver_lastname.upper()},
                    "cbc:JobTitle":   {"_text": "Principal"},
                    "cac:IdentityDocumentReference": {
                        "cbc:ID": {"_text": driver_license.upper()}
                    },
                }],
            },
            "cac:Delivery": {
                "cac:DeliveryAddress": _guia_address(
                    arrival_ubigeo, arrival_address, arrival_establishment if reason == "04" else None),
                "cac:Despatch": {
                    "cac:DespatchAddress": _guia_address(
                        departure_ubigeo, departure_address, departure_establishment if reason == "04" else None),
                },
            },
            "cac:TransportHandlingUnit": {
                "cac:TransportEquipment": {
                    "cbc:ID": {"_text": re.sub(r"[^A-Z0-9]", "", vehicle_plate.upper())}
                }
            },
        },
        "cac:DespatchLine": lines,
    }

    return {"fileName": file_name, "documentBody": body}


def _official_guia_pdf(cdr_url: str) -> str | None:
    """
    SUNAT's receipt (CDR) of a guide carries the link that its QR code opens: the
    official PDF, equal to the one of the SUNAT portal. Invoices do not have it.
    """
    try:
        resp = requests.get(cdr_url, timeout=15)
        resp.raise_for_status()
        with zipfile.ZipFile(io.BytesIO(resp.content)) as receipt:
            xml = "".join(
                receipt.read(name).decode("utf-8", "replace")
                for name in receipt.namelist() if name.lower().endswith(".xml")
            )
        link = re.search(r"<cbc:DocumentDescription>\s*(https://e-factura\.sunat\.gob\.pe/[^<\s]+)", xml)
        return html.unescape(link.group(1)) if link else None
    except (requests.RequestException, zipfile.BadZipFile) as e:
        logger.warning(f"guia official pdf: {type(e).__name__}")
        return None


class SunatClient:
    def __init__(self, persona_id: str, persona_token: str):
        self._persona_id = persona_id
        self._token = persona_token

    def send_invoice(
        self,
        doc_type_code: str,
        series: str,
        number: str,
        currency: str,
        customer_scheme_id: str,
        customer_doc_number: str,
        customer_name: str,
        customer_address: str,
        items: list,
        price_includes_igv: bool,
        payment_type: str = "Contado",
    ) -> dict:
        """Submit invoice to apisunat. Returns the API response dict."""
        doc = build_document(
            doc_type_code=doc_type_code,
            series=series,
            number=number,
            currency=currency,
            customer_scheme_id=customer_scheme_id,
            customer_doc_number=customer_doc_number,
            customer_name=customer_name,
            customer_address=customer_address,
            items=items,
            price_includes_igv=price_includes_igv,
            payment_type=payment_type,
        )
        payload = {
            "personaId":   self._persona_id,
            "personaToken": self._token,
            "fileName":    doc["fileName"],
            "documentBody": doc["documentBody"],
        }
        import json as _json
        logger.info(f"Sending to apisunat: {doc['fileName']}")
        logger.info(f"apisunat payload: {_json.dumps(doc["documentBody"], ensure_ascii=False)[:2000]}")
        resp = requests.post(_APISUNAT_URL, json=payload, timeout=30)
        if not resp.ok:
            logger.error(f"apisunat {resp.status_code}: {resp.text[:500]}")
            resp.raise_for_status()
        result = resp.json()
        logger.info(f"apisunat response: {str(result)[:400]}")

        status = result.get("status", "")
        faults = result.get("faults") or []
        accepted = status not in ("RECHAZADO",) and not faults
        pending  = status == "PENDIENTE"

        return {
            "accepted": accepted,
            "pending":  pending,
            "documentId": result.get("documentId"),
            "pdfUrl":  result.get("pdf", {}).get("A4") or result.get("pdfUrl"),
            "xmlUrl":  result.get("xml"),
            "faults":  faults,
            "raw":     result,
        }

    def send_guia(self, **guia) -> dict:
        """
        Submit guia de remision to apisunat and wait for SUNAT's answer.
        Takes the arguments of build_guia_document.
        """
        doc = build_guia_document(**guia)
        payload = {
            "personaId":    self._persona_id,
            "personaToken": self._token,
            "fileName":     doc["fileName"],
            "documentBody": doc["documentBody"],
        }
        import json as _json
        logger.info(f"Sending guia to apisunat: {doc['fileName']}")
        logger.info(f"apisunat guia payload: {_json.dumps(doc["documentBody"], ensure_ascii=False)[:2000]}")
        resp = requests.post(_APISUNAT_URL, json=payload, timeout=30)
        if not resp.ok:
            logger.error(f"apisunat guia {resp.status_code}: {resp.text[:500]}")
            resp.raise_for_status()
        result = resp.json()
        logger.info(f"apisunat guia response: {str(result)[:400]}")

        # sendBill only queues the guide: SUNAT accepts or rejects it seconds later
        document_id = result.get("documentId")
        for _ in range(8):
            if not document_id or result.get("status") != "PENDIENTE":
                break
            time.sleep(4)
            try:
                result = requests.get(_APISUNAT_DOC_URL.format(document_id), timeout=10).json()
            except (requests.RequestException, ValueError) as e:
                logger.warning(f"apisunat guia status: {type(e).__name__}")

        status = result.get("status", "")
        pdf_url = _official_guia_pdf(result["cdr"]) if status == "ACEPTADO" and result.get("cdr") else None
        if status == "ACEPTADO":
            store_guia(doc["fileName"], {"pdf": pdf_url, "xml": result.get("xml"), "cdr": result.get("cdr")})
        if document_id and not pdf_url:
            pdf_url = f"https://apisunat.com/pdf/{document_id}/A4/{doc['fileName']}.PDF"
        return {
            "accepted":   status == "ACEPTADO",
            "pending":    status == "PENDIENTE",
            "documentId": document_id,
            "pdfUrl":     pdf_url,
            "xmlUrl":     result.get("xml"),
            "faults":     result.get("faults") or [],
            "notes":      result.get("notes") or [],
            "raw":        result,
        }
