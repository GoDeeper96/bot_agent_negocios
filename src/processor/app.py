"""
Processor Lambda — main bot logic.

Conversation states:
  idle          → waiting for input
  collecting    → accumulating messages + extracting data
  confirming    → preview shown, waiting for sí/no
  email_preview → cotización confirmed, email preview shown, waiting for sí/no
  email         → invoice sent to SUNAT, asking about PDF email
"""
import json
import logging
import math
import os
import time
from datetime import datetime

import boto3

from auth import get_token
from claude_client import GeminiClient
from pos_api import PosApiClient, PosApiError
from session import Session, SessionManager
from sunat_client import (
    GUIA_OWN_RECEIVER_REASONS, GUIA_REASONS, GUIA_SUPPLIER_REASONS, SunatClient, _PERU_TZ, _ubigeo,
)
from whatsapp import WhatsAppClient

logger = logging.getLogger()
logger.setLevel(logging.INFO)

def _fmt_price(price: float) -> str:
    """Format unit price with min 2 decimal places, up to 4, stripping trailing zeros."""
    s = f"{price:.4f}".rstrip('0')
    decimals = len(s) - s.index('.') - 1
    if decimals < 2:
        decimals = 2
    return f"{price:,.{decimals}f}"


# ---------------------------------------------------------------------------
# Config loaded from SSM once per container
# ---------------------------------------------------------------------------
_config = None


def _load_config() -> dict:
    global _config
    if _config:
        return _config

    ssm = boto3.client('ssm', region_name='us-west-2')
    prefix = os.environ['SSM_PREFIX']

    names = [
        f"{prefix}/meta/token",
        f"{prefix}/meta/phone_number_id",
        f"{prefix}/allowed_numbers",
        f"{prefix}/gemini/api_key",
        f"{prefix}/cognito/username",
        f"{prefix}/cognito/password",
        f"{prefix}/cognito/client_id",
        f"{prefix}/pos_api/base_url",
        f"{prefix}/sunat/persona_id",
        f"{prefix}/sunat/persona_token",
    ]

    resp = ssm.get_parameters(Names=names, WithDecryption=True)
    params = {p['Name'].split('/')[-1]: p['Value'] for p in resp['Parameters']}

    _config = {
        'meta_token': params['token'],
        'phone_number_id': params['phone_number_id'],
        'allowed_numbers': [n.strip() for n in params['allowed_numbers'].split(',')],
        'gemini_api_key': params['api_key'],
        'cognito_username': params['username'],
        'cognito_password': params['password'],
        'cognito_client_id': params['client_id'],
        'pos_api_base_url': params['base_url'],
        'sunat_persona_id': params.get('persona_id', ''),
        'sunat_persona_token': params.get('persona_token', ''),
    }
    return _config


def handler(event, context):
    """Entry point — invoked async by webhook Lambda."""
    try:
        phone      = event['from']
        text       = event['text'].strip()
        message_id = event.get('message_id', '')

        config = _load_config()

        # Security: only whitelisted numbers
        if phone not in config['allowed_numbers']:
            logger.warning(f"Blocked message from unauthorized number: {phone}")
            return

        wa = WhatsAppClient(config['meta_token'], config['phone_number_id'])
        sessions = SessionManager()
        session = sessions.get(phone)

        # Deduplicate: Meta occasionally delivers the same message twice
        if message_id and message_id == session.last_message_id:
            logger.warning(f"Duplicate message_id {message_id} — skipping")
            return

        if message_id:
            session.last_message_id = message_id

        _dispatch(phone, text, session, sessions, wa, config)

    except Exception as e:
        logger.exception(f"Unhandled error processing message: {e}")
        try:
            wa.send_text(phone, "⚠️ Ocurrió un error interno. Por favor intenta de nuevo.")
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Dispatcher
# ---------------------------------------------------------------------------

_CONFIRM_WORDS = {'si', 'sí', 'yes', 'confirmar', 'ok', 'dale', 'enviar'}
_CANCEL_WORDS  = {'no', 'cancelar', 'cancel', 'nope', '0'}
_MENU_OPTIONS  = {'1': 'factura', '2': 'cotizacion', '3': 'guia', '5': 'orden_compra',
                  '6': 'stock', '7': 'list_customers', '8': 'list_products'}
_EXAMPLES_MENU = {'4.1', '4.2', '4.3', '4.4'}

MENU_TEXT = (
    "Hola 👋 ¿Qué deseas crear?\n\n"
    "1️⃣  Factura\n"
    "2️⃣  Cotización\n"
    "3️⃣  Guía de Remisión\n"
    "4️⃣  Ver ejemplos\n"
    "5️⃣  Orden de Compra\n"
    "6️⃣  Movimiento de Stock\n"
    "7️⃣  Lista de Clientes\n"
    "8️⃣  Lista de Productos\n\n"
    "Responde con el número o envía directamente los datos.\n"
    "Escribe *0* en cualquier momento para cancelar."
)

_EXAMPLES_SUBMENU = (
    "*4️⃣ Ejemplos de uso*\n\n"
    "4️⃣.1️⃣  Ejemplo Factura\n"
    "4️⃣.2️⃣  Ejemplo Cotización\n"
    "4️⃣.3️⃣  Ejemplo Guía de Remisión\n"
    "4️⃣.4️⃣  Ejemplo Orden de Compra\n\n"
    "Responde con *4.1*, *4.2*, *4.3* o *4.4*"
)

_EXAMPLE_FACTURA = (
    "*📋 Ejemplo de Factura:*\n\n"
    "```\n"
    "Factura para IMPORTACIONES ABC S.A.C.\n"
    "RUC 20512345678\n"
    "correo: compras@importacionesabc.com\n\n"
    "- 50 bolsas arroz 50kg a $18.00 c/u\n"
    "- 20 cajas aceite vegetal a $45.00 c/u\n\n"
    "Precios más IGV\n"
    "```\n\n"
    "_Puedes enviarlo así o con tus propios datos._\n"
    "Escribe *1* para crear una factura."
)

_EXAMPLE_COTIZACION = (
    "*📋 Ejemplo de Cotización:*\n\n"
    "```\n"
    "Cotización para DISTRIBUIDORA NORTE S.R.L.\n"
    "RUC 20601234567\n"
    "Atención: Ing. Carlos Ruiz\n"
    "correo: carlos.ruiz@dnorte.com\n\n"
    "- Harina de trigo 100 sacos 50kg a $22.00\n"
    "- Azúcar rubia 80 bolsas 50kg a $28.00\n\n"
    "Precios más IGV\n"
    "Válido 15 días\n"
    "Pago: Contado (depósito en cuenta)\n"
    "```\n\n"
    "_Puedes enviarlo así o con tus propios datos._\n"
    "Escribe *2* para crear una cotización."
)

_EXAMPLE_GUIA = (
    "*📋 Ejemplo de Guía de Remisión:*\n\n"
    "```\n"
    "Guía de remisión por venta para TRANSPORTES EL RAPIDO S.A.C.\n"
    "RUC 20512345678\n"
    "Factura: E001-474\n\n"
    "Bienes:\n"
    "- 50 bolsas arroz 50kg c/u\n"
    "- 20 cajas aceite vegetal\n"
    "Peso total: 2500 KG\n\n"
    "Partida: Cal. Los Eucaliptos Mz A Lote 5, Villa El Salvador, Lima\n"
    "Llegada: Av. Industrial 450, Ate, Lima\n"
    "Fecha traslado: 2026-04-28\n\n"
    "Conductor: Juan Perez Quispe\n"
    "DNI: 45678901\n"
    "Licencia: Q45678901\n"
    "Placa: ABC-123\n"
    "```\n\n"
    "_Puedes enviarlo así o con tus propios datos._\n"
    "Escribe *3* para crear una guía de remisión."
)

_EXAMPLE_ORDEN_COMPRA = (
    "*📋 Ejemplo de Orden de Compra:*\n\n"
    "```\n"
    "Orden de compra para CORPORACION INDUSTRIAL LOSARO S.A.C.\n"
    "RUC 20215195539\n"
    "Email: ventas@losaro.pe\n\n"
    "- Código A10000095 - Potasa Caustica (KG)\n"
    "  5,000 KG a $1.12 c/u\n\n"
    "Forma de pago: Contado contra entrega\n"
    "Lugar de entrega: Cal. Los Eucaliptos Mza A Lote 5, Villa El Salvador\n"
    "Tiempo de entrega: 25/02/2026\n"
    "Moneda: USD\n"
    "```\n\n"
    "_Puedes enviarlo así o con tus propios datos._\n"
    "Escribe *5* para crear una orden de compra."
)


def _detect_doc_intent(text_lower: str) -> str | None:
    """Return doc_type if the message clearly signals an intent, else None."""
    if any(k in text_lower for k in ('orden de compra', 'purchase order')):
        return 'orden_compra'
    if any(k in text_lower for k in ('cotizacion', 'cotización', 'cotizar')):
        return 'cotizacion'
    if any(k in text_lower for k in ('guia de remision', 'guía de remisión', 'guia remision')):
        return 'guia'
    if any(k in text_lower for k in ('factura', 'facturar')):
        return 'factura'
    if 'boleta' in text_lower:
        return 'boleta'
    return None


def _handle_example(phone, option: str, wa):
    examples = {
        '4.1': _EXAMPLE_FACTURA,
        '4.2': _EXAMPLE_COTIZACION,
        '4.3': _EXAMPLE_GUIA,
        '4.4': _EXAMPLE_ORDEN_COMPRA,
    }
    wa.send_text(phone, examples[option])


def _dispatch(phone, text, session, sessions, wa, config):
    text_lower = text.lower().strip()

    # Global cancel / back to menu — works in any state
    if text_lower in _CANCEL_WORDS and session.state != 'idle':
        sessions.clear(phone)
        wa.send_text(phone, "Operación cancelada.\n\n" + MENU_TEXT)
        return

    # Examples submenu — works from any state
    if text_lower == '4':
        wa.send_text(phone, _EXAMPLES_SUBMENU)
        return
    if text_lower in _EXAMPLES_MENU:
        _handle_example(phone, text_lower, wa)
        return

    # Lists — stateless, work from any state
    if text_lower == '7':
        _handle_list_customers(phone, wa)
        return
    if text_lower == '8':
        _handle_list_products(phone, wa)
        return

    # Idle: show menu or detect doc type from first message
    if session.state == 'idle':
        if text_lower in _MENU_OPTIONS:
            selected = _MENU_OPTIONS[text_lower]
            if selected == 'stock':
                session.state = 'stock_collecting'
                sessions.save(session)
                wa.send_text(phone,
                    "📦 *Movimiento de Stock*\n\n"
                    "Envíame los datos del movimiento. Ejemplos:\n"
                    "• _Ingresé 5000 KG de Potasa Caustica, OC-2026-0001_\n"
                    "• _Recibí 1000 KG TRIPOLIFOSFATO DE SODIO, ref factura F001-123_\n"
                    "• _Salida de 200 KG Ácido Acético por venta_\n\n"
                    "_Escribe *0* para cancelar._"
                )
                return
            session.doc_type = selected
            session.state = 'collecting'
            sessions.save(session)
            wa.send_text(phone, f"*{session.doc_type.capitalize()}* seleccionada ✅\nEnvíame los datos del cliente y productos.")
        else:
            # If intent detected → skip menu, go straight to extraction
            # If no intent → show menu so user can pick doc type
            detected = _detect_doc_intent(text_lower)
            session.state = 'collecting'
            session.add_message(text)
            if detected:
                session.doc_type = detected
                sessions.save(session)
                _handle_collecting(phone, None, session, sessions, wa, config)
            else:
                sessions.save(session)
                wa.send_text(phone, MENU_TEXT)
        return

    if session.state == 'collecting':
        # If they reply with a menu number now, set doc type
        if text_lower in _MENU_OPTIONS:
            session.doc_type = _MENU_OPTIONS[text_lower]
            sessions.save(session)
            wa.send_text(phone, f"*{session.doc_type.capitalize()}* seleccionada ✅")
            # Re-run extraction with doc_type now known
            _handle_collecting(phone, None, session, sessions, wa, config)
        else:
            _handle_collecting(phone, text, session, sessions, wa, config)

    elif session.state == 'confirming':
        if text_lower in _CONFIRM_WORDS:
            _handle_submit(phone, session, sessions, wa, config)
        else:
            # Treat as additional info, re-extract
            _handle_collecting(phone, text, session, sessions, wa, config)

    elif session.state == 'email_preview':
        if text_lower in _CONFIRM_WORDS:
            _handle_send_cotizacion_email(phone, session, sessions, wa, config)
        else:
            sessions.clear(phone)
            wa.send_text(phone, "Entendido, no se enviará el email. ✅\n\n" + MENU_TEXT)

    elif session.state == 'oc_email_preview':
        if text_lower in _CONFIRM_WORDS:
            _handle_send_orden_compra_email(phone, session, sessions, wa, config)
        else:
            sessions.clear(phone)
            wa.send_text(phone, "Entendido, no se enviará el email. ✅\n\n" + MENU_TEXT)

    elif session.state == 'email':
        if text_lower in _CONFIRM_WORDS:
            _handle_send_email(phone, session, sessions, wa, config)
        else:
            sessions.clear(phone)
            wa.send_text(phone, "Entendido, no se enviará el PDF. ✅")

    elif session.state == 'stock_collecting':
        _handle_stock_collecting(phone, text, session, sessions, wa, config)

    elif session.state == 'stock_confirming':
        if text_lower in _CONFIRM_WORDS:
            _handle_stock_submit(phone, session, sessions, wa, config)
        else:
            sessions.clear(phone)
            wa.send_text(phone, "Movimiento cancelado. ✅\n\n" + MENU_TEXT)


# ---------------------------------------------------------------------------
# List handlers (stateless — respond immediately, no session change)
# ---------------------------------------------------------------------------

def _handle_list_customers(phone, wa):
    try:
        pos = PosApiClient('', '')
        customers = pos.list_customers()
    except Exception as e:
        logger.error(f"list_customers error: {e}")
        wa.send_text(phone, "❌ No se pudo obtener la lista de clientes.")
        return

    if not customers:
        wa.send_text(phone, "No hay clientes registrados aún.")
        return

    customers = sorted(customers, key=lambda c: (c.get('name') or ''))

    rows = []
    for i, c in enumerate(customers, 1):
        name  = (c.get('name') or '-')[:28]
        ruc   = (c.get('documentNumber') or '-')
        email = (c.get('email') or '')
        rows.append((str(i), name, ruc, email))

    w_n    = max(len(r[0]) for r in rows)
    w_name = max(len(r[1]) for r in rows)
    w_ruc  = max(len(r[2]) for r in rows)

    hdr = f"{'#':<{w_n}}  {'NOMBRE':<{w_name}}  {'RUC':<{w_ruc}}  EMAIL"
    sep = f"{'─'*w_n}  {'─'*w_name}  {'─'*w_ruc}  {'─'*24}"
    table_lines = [hdr, sep] + [
        f"{n:<{w_n}}  {name:<{w_name}}  {ruc:<{w_ruc}}  {email}"
        for n, name, ruc, email in rows
    ]
    msg = f"👥 *CLIENTES REGISTRADOS ({len(customers)})*\n```\n" + "\n".join(table_lines) + "\n```"
    wa.send_text(phone, msg)


def _handle_list_products(phone, wa):
    try:
        pos = PosApiClient('', '')
        products = pos.list_products()
    except Exception as e:
        logger.error(f"list_products error: {e}")
        wa.send_text(phone, "❌ No se pudo obtener la lista de productos.")
        return

    if not products:
        wa.send_text(phone, "No hay productos registrados aún.")
        return

    products = sorted(products, key=lambda p: (p.get('sku') or ''))

    batch_size = 50
    total = len(products)
    batches = [products[i:i + batch_size] for i in range(0, total, batch_size)]

    for batch_idx, batch in enumerate(batches):
        rows = []
        for p in batch:
            sku   = (p.get('sku') or '-')[:12]
            name  = (p.get('name') or '-')[:32]
            price = p.get('basePrice')
            unit  = (p.get('unit') or 'kg').lower()
            meta  = p.get('metadata') or {}
            pen_only = meta.get('precio_en_soles', False)
            if pen_only:
                price_str = "S/. consultar"
            elif price and price > 0.01:
                price_str = f"${price:g}/{unit}"
            else:
                price_str = "consultar"
            rows.append((sku, name, price_str))

        w_sku  = max(len(r[0]) for r in rows)
        w_name = max(len(r[1]) for r in rows)

        hdr = f"{'SKU':<{w_sku}}  {'NOMBRE':<{w_name}}  PRECIO"
        sep = f"{'─'*w_sku}  {'─'*w_name}  {'─'*14}"
        table_lines = [hdr, sep] + [
            f"{sku:<{w_sku}}  {name:<{w_name}}  {price}"
            for sku, name, price in rows
        ]

        part_label = f" ({batch_idx+1}/{len(batches)})" if len(batches) > 1 else ""
        msg = f"📦 *PRODUCTOS ({total}){part_label}*\n```\n" + "\n".join(table_lines) + "\n```"
        wa.send_text(phone, msg)


# ---------------------------------------------------------------------------
# Customer auto-fill helper
# ---------------------------------------------------------------------------

def _autofill_customer_from_db(extracted: dict, missing: list):
    """
    If customer name is known but RUC/email is in missing_fields,
    try a DB lookup and merge found data in-place so the user isn't asked for it.
    """
    cust = extracted.get('customer', {})
    name = cust.get('name')
    if not name:
        return
    needs_ruc   = any(f in missing for f in ('customer_ruc', 'customer_doc'))
    needs_email = 'customer_email' in missing
    if not needs_ruc and not needs_email:
        return

    try:
        pos = PosApiClient('', '')
        db = pos.search_customer(name)
        if not db:
            return

        doc_number = db.get('documentNumber')
        doc_type   = db.get('documentType', '')
        email      = db.get('email')
        address    = db.get('address')

        if needs_ruc and doc_number:
            if doc_type == 'RUC':
                cust['ruc'] = doc_number
                for f in ('customer_ruc', 'customer_doc'):
                    if f in missing:
                        missing.remove(f)
            elif doc_type == 'DNI':
                cust['dni'] = doc_number
                if 'customer_doc' in missing:
                    missing.remove('customer_doc')

        if needs_email and email:
            cust['email'] = email
            if 'customer_email' in missing:
                missing.remove('customer_email')

        if address and not cust.get('address'):
            cust['address'] = address

        logger.info(f"Auto-filled customer from DB: {name} → RUC={cust.get('ruc')} email={cust.get('email')}")

    except Exception as e:
        logger.warning(f"Customer DB auto-fill failed for '{name}': {e}")


# ---------------------------------------------------------------------------
# Stock movement flow
# ---------------------------------------------------------------------------

_MOVEMENT_TYPE_LABELS = {
    'entry':      'Ingreso',
    'exit':       'Salida',
    'adjustment': 'Ajuste',
}
_REASON_LABELS = {
    'purchase':   'Compra',
    'return':     'Devolución',
    'initial':    'Stock inicial',
    'adjustment': 'Ajuste',
    'sale':       'Venta',
    'damage':     'Daño',
    'expired':    'Vencido',
    'correction': 'Corrección',
}


def _handle_stock_collecting(phone, text, session, sessions, wa, config):
    session.add_message(text)
    session.state = 'stock_collecting'

    gemini = GeminiClient(config['gemini_api_key'])
    try:
        extracted = gemini.extract_stock_movement(session.messages)
    except Exception as e:
        logger.error(f"Gemini stock extraction failed: {e}")
        wa.send_text(phone, "No pude entender el movimiento. ¿Puedes darme más detalles?")
        sessions.save(session)
        return

    session.extracted = extracted
    missing = extracted.get('missing_fields', [])

    if missing:
        lines = ["⚠️ *Falta información:*"]
        if 'product_name' in missing:
            lines.append("  • 📦 Nombre o SKU del producto")
        if 'quantity' in missing:
            lines.append("  • 🔢 Cantidad")
        lines.append("\nPor favor envíame los datos que faltan.\n_Escribe *0* para cancelar._")
        wa.send_text(phone, '\n'.join(lines))
        sessions.save(session)
        return

    # All data present — show preview
    session.state = 'stock_confirming'
    sessions.save(session)

    mv_type  = extracted.get('movement_type', 'entry')
    reason   = extracted.get('reason', 'purchase')
    product  = extracted.get('product_name') or extracted.get('sku', '?')
    qty      = extracted.get('quantity', 0)
    unit     = extracted.get('unit', 'KG')
    ref      = extracted.get('reference')
    notes    = extracted.get('notes')
    sku      = extracted.get('sku')

    sep   = "─────────────────────"
    emoji = "📥" if mv_type == 'entry' else ("📤" if mv_type == 'exit' else "🔄")
    lines = [
        f"*{emoji} {_MOVEMENT_TYPE_LABELS.get(mv_type, mv_type).upper()} DE STOCK*",
        sep,
        f"📦 *{product.upper()}*",
    ]
    if sku:
        lines.append(f"   SKU: {sku}")
    lines.append(f"🔢 Cantidad: *{qty:g} {unit}*")
    lines.append(f"📋 Motivo: {_REASON_LABELS.get(reason, reason)}")
    if ref:
        lines.append(f"🔖 Referencia: {ref}")
    if notes:
        lines.append(f"📝 Obs: {notes}")
    lines += [sep, "¿Confirmar movimiento? Responde *sí* o *no*\n_Escribe *0* para cancelar._"]

    wa.send_text(phone, '\n'.join(lines))


def _handle_stock_submit(phone, session, sessions, wa, config):
    extracted = session.extracted
    mv_type   = extracted.get('movement_type', 'entry')
    product   = extracted.get('product_name') or ''
    sku       = extracted.get('sku')
    quantity  = float(extracted.get('quantity', 0))
    reason    = extracted.get('reason', 'purchase')
    reference = extracted.get('reference')
    notes     = extracted.get('notes')

    wa.send_text(phone, "⏳ Registrando movimiento...")

    try:
        pos = PosApiClient('', '')

        # Find product in DB
        db_product = None
        if sku:
            db_product = pos.search_product_by_sku(sku)
        if not db_product and product:
            db_product = pos.search_product(product)

        if not db_product:
            wa.send_text(phone,
                f"❌ No encontré el producto *{sku or product}* en el sistema.\n"
                "Verifica el nombre o SKU e intenta de nuevo.")
            sessions.clear(phone)
            return

        product_id   = db_product.get('productId')
        product_name = db_product.get('name', product)

        if mv_type == 'exit':
            result = pos.create_stock_exit(product_id, quantity, reason, reference, notes)
        else:
            result = pos.create_stock_entry(product_id, quantity, reason, reference, notes)

        mv_id  = (result.get('data') or result).get('movementId', '')
        emoji  = "📥" if mv_type != 'exit' else "📤"
        action = _MOVEMENT_TYPE_LABELS.get(mv_type, mv_type)
        wa.send_text(phone,
            f"✅ {emoji} *{action}* registrada correctamente.\n"
            f"📦 {product_name}\n"
            f"🔢 {quantity:g} {extracted.get('unit','KG')}\n"
            + (f"🔖 Ref: {reference}\n" if reference else "")
            + (f"ID: {mv_id}" if mv_id else "")
        )

    except Exception as e:
        logger.exception(f"Stock movement error: {e}")
        wa.send_text(phone, f"❌ Error al registrar el movimiento: {e}")
    finally:
        sessions.clear(phone)


# ---------------------------------------------------------------------------
# State: collecting
# ---------------------------------------------------------------------------

def _handle_collecting(phone, text, session, sessions, wa, config):
    if text:
        session.add_message(text)
    session.state = 'collecting'

    gemini = GeminiClient(config['gemini_api_key'])

    try:
        extracted = gemini.extract_invoice_data(session.messages, doc_type=session.doc_type)
    except Exception as e:
        logger.error(f"Gemini extraction failed: {e}")
        wa.send_text(phone, "No pude entender el mensaje. ¿Puedes darme más detalles?")
        sessions.save(session)
        return

    # Session doc_type always wins over Gemini's guess
    if session.doc_type:
        extracted['doc_type'] = session.doc_type

    session.extracted = extracted
    missing = extracted.get('missing_fields', [])

    # Customer auto-fill: if name is known but RUC/email missing, try DB lookup
    _autofill_customer_from_db(extracted, missing)

    # Remove doc_type from missing if already set by user
    if session.doc_type and 'doc_type' in missing:
        missing = [f for f in missing if f != 'doc_type']

    # RUC only required for factura — cotizacion/boleta accept RUC or DNI
    doc_now = extracted.get('doc_type')
    if doc_now in ('cotizacion', 'boleta', 'guia', 'orden_compra'):
        missing = [f for f in missing if f != 'customer_ruc']
    # For cotizacion/boleta: require at least one of RUC or DNI
    if doc_now in ('cotizacion', 'boleta'):
        cust = extracted.get('customer', {})
        if not cust.get('ruc') and not cust.get('dni'):
            missing = [f for f in missing if f != 'customer_ruc']
            if 'customer_doc' not in missing:
                missing.append('customer_doc')
    # For orden_compra: RUC/DNI and email are all optional
    if doc_now == 'orden_compra':
        missing = [f for f in missing if f not in ('customer_ruc', 'customer_doc', 'customer_email')]

    # Email is optional — never block the flow on it
    missing = [f for f in missing if f != 'customer_email']

    # Guia fields are only required when the document is actually a guia
    if doc_now != 'guia':
        missing = [f for f in missing if not f.startswith('guia_')]
    else:
        missing = _guia_missing(extracted)

    if missing:
        preview = _format_partial_preview(extracted)
        missing_msg = _format_missing(missing)
        wa.send_text(phone, f"{preview}\n\n{missing_msg}\n\n_Escribe *0* para cancelar._")
        sessions.save(session)
    else:
        session.state = 'confirming'
        doc_type_now = extracted.get('doc_type')
        if doc_type_now == 'cotizacion':
            preview      = _format_cotizacion_preview(extracted)
            confirm_text = "¿Confirmar datos? Responde *sí* o *no*\n_Escribe *0* para cancelar._"
        elif doc_type_now == 'guia':
            preview      = _format_guia_preview(extracted)
            confirm_text = "¿Confirmar y emitir guía? Responde *sí* o *no*\n_Escribe *0* para cancelar._"
        elif doc_type_now == 'orden_compra':
            preview      = _format_orden_compra_preview(extracted)
            confirm_text = "¿Confirmar datos? Responde *sí* o *no*\n_Escribe *0* para cancelar._"
        else:
            preview      = _format_full_preview(extracted)
            confirm_text = "¿Confirmar y enviar? Responde *sí* o *no*\n_Escribe *0* para cancelar._"
        wa.send_text(phone, f"{preview}\n\n{confirm_text}")
        sessions.save(session)


# ---------------------------------------------------------------------------
# State: submit
# ---------------------------------------------------------------------------

def _handle_submit(phone, session, sessions, wa, config):
    doc_type_now = session.doc_type or session.extracted.get('doc_type')
    if doc_type_now == 'cotizacion':
        _handle_cotizacion_confirmed(phone, session, sessions, wa, config)
        return
    if doc_type_now == 'guia':
        _handle_guia_submit(phone, session, sessions, wa, config)
        return
    if doc_type_now == 'orden_compra':
        _handle_orden_compra_confirmed(phone, session, sessions, wa, config)
        return

    wa.send_text(phone, "⏳ Procesando...")

    extracted = session.extracted

    try:
        token = get_token(
            cognito_region='us-west-2',
            client_id=config['cognito_client_id'],
            username=config['cognito_username'],
            password=config['cognito_password'],
        )
        pos = PosApiClient(config['pos_api_base_url'], token)

        # 1. Resolve customer
        customer = _resolve_customer(extracted, pos)
        if isinstance(customer, str):
            # customer is an error/question message for the user
            wa.send_text(phone, customer)
            sessions.save(session)
            return

        # 2. Get document series
        doc_type_map  = {'factura': '01', 'boleta': '03'}
        doc_type_code = doc_type_map.get(session.doc_type or extracted.get('doc_type', ''), '01')
        doc_label     = 'Factura' if doc_type_code == '01' else 'Boleta'
        series = pos.get_document_series(doc_type_code)
        if not series:
            wa.send_text(phone, f"❌ No se encontró serie de documentos activa para {doc_label}.")
            sessions.clear(phone)
            return

        # 3. Create sale
        items = extracted.get('items', [])
        currency = extracted.get('currency', 'USD')
        price_includes_igv = extracted.get('price_includes_igv', False)

        sale_payload = {
            'customerId':       customer.get('customerId'),
            'customerName':     customer.get('name'),
            'customerDocument': customer.get('documentNumber'),
            'documentType':     doc_type_code,
            'currency':         currency,
            'warehouseId':      'warehouse-lichan',
            'notes':            extracted.get('notes') or extracted.get('delivery') or '',
        }
        sale = pos.create_sale(sale_payload)
        sale_id = sale['saleId']

        # 4. Add items — unitPrice in sale currency (API converts to cents internally)
        for item in items:
            base_price = float(item['unit_price'])
            # API expects price WITH IGV included; use 4 decimals to avoid precision loss
            # on USD prices like 1.40 × 1.18 = 1.652 (would round to 1.65 at 2 decimals)
            unit_price_with_igv = round(base_price if price_includes_igv else base_price * 1.18, 4)
            pos.add_sale_item(sale_id, {
                'productId':   item.get('sku') or 'product-freehand-lichan',
                'productName': _build_product_name(item),
                'productSku':  item.get('sku') or 'LIBRE',
                'productUom':  item.get('unit', 'UNIDADES'),
                'quantity':    float(item['quantity']),
                'unitPrice':   unit_price_with_igv,
            })

        # 5. Add payment (amount in SOLES, API converts to cents internally)
        total_soles = sum(
            float(i['unit_price']) * float(i['quantity']) * (1 if price_includes_igv else 1.18)
            for i in items
        )
        total_soles = round(total_soles, 2)
        pos.add_payment(sale_id, {
            'paymentMethod':  'cash',
            'amount':         total_soles,
            'receivedAmount': total_soles,
        })

        # 6. Complete sale — assigns document number and submits to SUNAT internally
        complete_resp = pos.complete_sale(sale_id, {})
        logger.info(f"complete_sale response: {str(complete_resp)[:400]}")

        full_number  = complete_resp.get('documentNumber') or complete_resp.get('documentFullNumber', '')
        sunat_status = complete_resp.get('sunatStatus', '')   # 'accepted', 'pending', 'rejected', None
        sunat_msg    = complete_resp.get('sunatMessage', '') or ''
        pdf_url      = complete_resp.get('pdfUrl') or ''
        logger.info(f"Parsed: full_number={full_number} sunatStatus={sunat_status} pdfUrl={pdf_url}")

        session.last_sale_id    = sale_id
        session.last_email      = extracted.get('customer', {}).get('email')
        session.last_pdf_url    = pdf_url
        session.last_xml_url       = complete_resp.get('xmlUrl') or ''
        session.last_sunat_doc_id  = complete_resp.get('sunatDocumentId') or ''
        session.last_full_number = full_number
        session.last_doc_label  = doc_label

        sessions.save(session)

        sunat_ok = sunat_status in ('accepted', 'sent', 'pending')

        if sunat_ok or (full_number and not sunat_msg):
            session.state = 'email'
            sessions.save(session)
            msg = f"✅ {doc_label} *{full_number}* enviada a SUNAT."
            if pdf_url:
                msg += f"\n\n📄 PDF: {pdf_url}"
            if session.last_email:
                msg += f"\n\n¿Enviar por correo a *{session.last_email}*? Responde *sí* o *no*"
                wa.send_text(phone, msg)
            else:
                wa.send_text(phone, msg)
                sessions.clear(phone)
        else:
            msg = f"✅ {doc_label} *{full_number}* creada."
            if sunat_msg:
                msg += f"\n⚠️ SUNAT: {sunat_msg}"
            wa.send_text(phone, msg)
            sessions.clear(phone)

    except PosApiError as e:
        logger.error(f"POS API error: {e}")
        wa.send_text(phone, f"❌ Error al procesar: {e}")
        sessions.clear(phone)
    except Exception as e:
        logger.exception(f"Unexpected error during submit: {e}")
        wa.send_text(phone, "❌ Error inesperado. Por favor intenta de nuevo.")
        sessions.clear(phone)


# ---------------------------------------------------------------------------
# Guia de Remision helpers
# ---------------------------------------------------------------------------

_GUIA_SERIE   = "T001"
_COMPANY_ADDR = "AV. GUILLERMO BILLINGHURST NRO. 1089 OFICINA 203 URB. SAN JUAN ZN. D- SAN JUAN DE MIRAFLORES - LIMA - LIMA"


def _next_guia_number(ssm_prefix: str) -> str:
    """Atomically increment and return the next guia number (zero-padded to 8 digits)."""
    ssm = boto3.client('ssm', region_name='us-west-2')
    param_name = f"{ssm_prefix}/guia_counter"
    try:
        resp = ssm.get_parameter(Name=param_name)
        current = int(resp['Parameter']['Value'])
    except Exception:
        current = 0
    next_val = current + 1
    ssm.put_parameter(Name=param_name, Value=str(next_val), Type='String', Overwrite=True)
    return str(next_val).zfill(8)


def _guia_reason(guia: dict) -> str:
    return guia.get('reason') or '01'


def _guia_ubigeos(guia: dict) -> tuple:
    """The district written in the address wins over the code the model read."""
    return (
        _ubigeo(guia.get('departure_address')) or guia.get('departure_ubigeo'),
        _ubigeo(guia.get('arrival_address')) or guia.get('arrival_ubigeo'),
    )


def _guia_missing(extracted: dict) -> list:
    """What SUNAT asks for depends on the reason, so it is checked here and not by the model."""
    guia = extracted.get('guia') or {}
    items = extracted.get('items') or []
    reason = _guia_reason(guia)
    has = lambda *fields: all(guia.get(f) for f in fields)
    dep_ubigeo, arr_ubigeo = _guia_ubigeos(guia)
    checks = {
        'items':              bool(items),
        'quantity':           all(i.get('quantity') for i in items),
        'guia_reason':        reason in GUIA_REASONS,
        'guia_receiver':      reason in GUIA_OWN_RECEIVER_REASONS or has('receiver_ruc', 'receiver_name'),
        'guia_supplier':      reason not in GUIA_SUPPLIER_REASONS or has('supplier_ruc', 'supplier_name'),
        'guia_establishment': reason != '04' or has('departure_establishment', 'arrival_establishment'),
        'guia_addresses':     has('departure_address', 'arrival_address'),
        'guia_district':      not has('departure_address', 'arrival_address') or bool(dep_ubigeo and arr_ubigeo),
        'guia_driver':        has('driver_firstname', 'driver_lastname', 'driver_dni', 'driver_license'),
        'guia_vehicle':       has('vehicle_plate'),
        'guia_weight':        has('total_weight_kg'),
        'guia_date':          has('transport_date'),
    }
    return [field for field, ok in checks.items() if not ok]


def _format_guia_preview(extracted: dict) -> str:
    guia = extracted.get('guia') or {}
    reason = _guia_reason(guia)
    items = extracted.get('items', [])
    sep = "─────────────────────"
    lines = [
        "*🚚 GUÍA DE REMISIÓN*",
        sep,
        f"📋 Motivo: *{GUIA_REASONS.get(reason, reason)}*",
    ]
    if reason in GUIA_OWN_RECEIVER_REASONS:
        lines.append("👤 Destinatario: *NEGOCIOS MULTIPLES LICHAN S.A.C.*")
    else:
        lines.append(f"👤 *{(guia.get('receiver_name') or '-').upper()}*")
        if guia.get('receiver_ruc'):
            lines.append(f"   RUC: {guia['receiver_ruc']}")
    if reason in GUIA_SUPPLIER_REASONS:
        lines.append(f"🏢 Proveedor: {(guia.get('supplier_name') or '-').upper()}")
        lines.append(f"   RUC: {guia.get('supplier_ruc') or '-'}")
    if guia.get('invoice_number'):
        lines.append(f"🧾 Factura: {guia['invoice_number'].upper()}")
    elif reason == '01':
        lines.append("🧾 _Sin factura relacionada_")
    lines.append(sep)
    lines.append("📦 *BIENES*")
    for item in items:
        qty = item.get('quantity', '?')
        unit = item.get('unit', '')
        lines.append(f"  • {item.get('description', '?')} — {qty} {unit}")
    if guia.get('total_weight_kg'):
        lines.append(f"   ⚖️ Peso total: {guia['total_weight_kg']} KG")
    lines.append(sep)
    if guia.get('departure_address'):
        lines.append(f"🏭 Partida:  {guia['departure_address']}")
    if guia.get('arrival_address'):
        lines.append(f"📍 Llegada:  {guia['arrival_address']}")
    if guia.get('transport_date'):
        lines.append(f"📅 Fecha traslado: {guia['transport_date']}")
    lines.append(sep)
    driver_name = ' '.join(filter(None, [guia.get('driver_firstname'), guia.get('driver_lastname')]))
    if driver_name:
        lines.append(f"🚗 Conductor: {driver_name}")
    if guia.get('driver_dni'):
        lines.append(f"   {'CE' if len(guia['driver_dni']) == 9 else 'DNI'}: {guia['driver_dni']}")
    if guia.get('driver_license'):
        lines.append(f"   Licencia: {guia['driver_license']}")
    if guia.get('vehicle_plate'):
        lines.append(f"   Placa: {guia['vehicle_plate'].upper()}")
    return '\n'.join(lines)


def _handle_guia_submit(phone, session, sessions, wa, config):
    wa.send_text(phone, "⏳ Emitiendo guía de remisión...")
    extracted = session.extracted
    guia = extracted.get('guia') or {}

    try:
        reason = _guia_reason(guia)
        dep_ubigeo, arr_ubigeo = _guia_ubigeos(guia)
        related_docs = []
        if guia.get('invoice_number'):
            # In a purchase or a pick-up the invoice is the supplier's
            issuer = guia.get('supplier_ruc') if reason in GUIA_SUPPLIER_REASONS else _COMPANY_RUC
            related_docs.append({'type': '01', 'number': guia['invoice_number'], 'issuer_ruc': issuer})

        sunat = SunatClient(
            persona_id=config['sunat_persona_id'],
            persona_token=config['sunat_persona_token'],
        )
        number = _next_guia_number(os.environ['SSM_PREFIX'])
        result = sunat.send_guia(
            serie=_GUIA_SERIE,
            number=number,
            reason=reason,
            receiver_ruc=guia.get('receiver_ruc') or '',
            receiver_name=guia.get('receiver_name') or '',
            supplier_ruc=guia.get('supplier_ruc'),
            supplier_name=guia.get('supplier_name'),
            related_docs=related_docs,
            items=extracted.get('items', []),
            total_weight_kg=float(guia['total_weight_kg']),
            departure_address=guia['departure_address'],
            departure_ubigeo=dep_ubigeo,
            departure_establishment=guia.get('departure_establishment'),
            arrival_address=guia['arrival_address'],
            arrival_ubigeo=arr_ubigeo,
            arrival_establishment=guia.get('arrival_establishment'),
            transport_date=guia.get('transport_date') or datetime.now(_PERU_TZ).strftime('%Y-%m-%d'),
            driver_firstname=guia.get('driver_firstname', ''),
            driver_lastname=guia.get('driver_lastname', ''),
            driver_dni=guia.get('driver_dni', ''),
            driver_license=guia.get('driver_license', ''),
            vehicle_plate=guia.get('vehicle_plate', ''),
            transport_mode=guia.get('transport_mode') or '02',
        )

        full_number = f"{_GUIA_SERIE}-{number}"
        if result['accepted']:
            msg = f"✅ Guía de remisión *{full_number}* aceptada por SUNAT."
        elif result['pending']:
            msg = f"⏳ Guía *{full_number}* enviada. SUNAT todavía no responde: revisa su estado antes de trasladar."
        else:
            faults = '; '.join(str(f) for f in result['faults']) or 'sin detalle'
            msg = f"❌ SUNAT no aceptó la guía *{full_number}*:\n{faults}"
        if result['notes']:
            msg += "\n\n⚠️ Observaciones de SUNAT:\n" + '\n'.join(str(n) for n in result['notes'])
        if result['accepted'] and result['pdfUrl']:
            msg += f"\n\n📄 PDF: {result['pdfUrl']}"
        wa.send_text(phone, msg)

        sessions.clear(phone)

    except Exception as e:
        logger.exception(f"Error submitting guia: {e}")
        wa.send_text(phone, f"❌ Error al emitir guía: {e}")
        sessions.clear(phone)


# ---------------------------------------------------------------------------
# State: email
# ---------------------------------------------------------------------------

def _fetch_sunat_doc(full_number: str, sunat_doc_id: str, persona_id: str, persona_token: str) -> dict:
    """
    Fetch XML and PDF URLs from apisunat.
    Tries getById first (if sunatDocumentId stored), then falls back to getAll by serie+number.
    Returns dict with 'xml' and 'pdf_url' keys.
    """
    import requests as _req

    def _parse(data: dict) -> dict:
        doc_id = data.get('id') or sunat_doc_id
        file_name = data.get('fileName', '')
        pdf_url = (data.get('pdf') or {}).get('A4')
        if not pdf_url and doc_id and file_name:
            pdf_url = f"https://back.apisunat.com/documents/{doc_id}/getPDF/A4/{file_name}.PDF"
        return {'xml': data.get('xml'), 'cdr': data.get('cdr'), 'pdf_url': pdf_url}

    if sunat_doc_id:
        try:
            resp = _req.get(
                f"https://back.apisunat.com/documents/{sunat_doc_id}/getById",
                params={"personaId": persona_id, "personaToken": persona_token},
                timeout=10,
            )
            if resp.ok:
                return _parse(resp.json())
        except Exception as e:
            logger.warning(f"getById failed: {e}")

    # Fallback: look up by serie + number via getAll
    if full_number and '-' in full_number:
        serie, number = full_number.split('-', 1)
        try:
            resp = _req.get(
                "https://back.apisunat.com/documents/getAll",
                params={"personaId": persona_id, "personaToken": persona_token,
                        "serie": serie, "number": number, "limit": 1},
                timeout=10,
            )
            if resp.ok:
                docs = resp.json()
                if docs:
                    return _parse(docs[0])
        except Exception as e:
            logger.warning(f"getAll fallback failed: {e}")

    return {'xml': None, 'pdf_url': None}


def _handle_send_email(phone, session, sessions, wa, config):
    from email_client import send_factura_email

    pdf_url       = session.last_pdf_url
    xml_url       = session.last_xml_url
    email         = session.last_email
    full_number   = session.last_full_number or ''
    doc_label     = session.last_doc_label or 'Factura'
    sunat_doc_id  = session.last_sunat_doc_id or ''

    if not email:
        wa.send_text(phone, "No hay correo registrado para el cliente.")
        sessions.clear(phone)
        return

    wa.send_text(phone, f"📧 Enviando {doc_label} {full_number} a *{email}*...")

    # Fetch XML, CDR and updated PDF URL from apisunat
    cdr_url = ''
    if config.get('sunat_persona_id') and config.get('sunat_persona_token'):
        import time as _time
        pid, ptok = config['sunat_persona_id'], config['sunat_persona_token']
        doc_data = _fetch_sunat_doc(full_number, sunat_doc_id, pid, ptok)
        xml_url  = doc_data.get('xml') or xml_url
        cdr_url  = doc_data.get('cdr') or ''
        pdf_url  = doc_data.get('pdf_url') or pdf_url
        # CDR lags ~30s behind XML (SUNAT processing time) — retry once if missing
        if not cdr_url:
            _time.sleep(20)
            doc_data2 = _fetch_sunat_doc(full_number, sunat_doc_id, pid, ptok)
            cdr_url = doc_data2.get('cdr') or ''
            if not xml_url:
                xml_url = doc_data2.get('xml') or xml_url
        logger.info(f"apisunat doc fetch: xml={bool(xml_url)} cdr={bool(cdr_url)} pdf={bool(pdf_url)}")

    ok = send_factura_email(
        to_email=email,
        doc_label=doc_label,
        full_number=full_number,
        pdf_url=pdf_url,
        xml_url=xml_url or None,
        cdr_url=cdr_url or None,
        ssm_prefix=os.environ['SSM_PREFIX'],
    )

    if ok:
        wa.send_text(phone, f"✅ {doc_label} enviada a *{email}*.")
    else:
        wa.send_text(phone, f"⚠️ No se pudo enviar el correo a {email}. El PDF está en:\n{pdf_url}")

    sessions.clear(phone)


# ---------------------------------------------------------------------------
# Customer resolution
# ---------------------------------------------------------------------------

def _resolve_customer(extracted: dict, pos: PosApiClient):
    """Look up customer by name. Returns customer dict or an error/question string."""
    cust  = extracted.get('customer', {})
    name  = cust.get('name')
    ruc   = cust.get('ruc')
    dni   = cust.get('dni')
    email = cust.get('email')

    doc_number = ruc or dni
    doc_type   = 'RUC' if ruc else ('DNI' if dni else None)

    if not name:
        return "Necesito el nombre del cliente para continuar."

    # Try lookup by name first
    found = pos.search_customer(name)
    if found:
        return found

    # Not found — need a document number to create
    if not doc_number:
        doc_hint = '*RUC* (factura) o *DNI* (boleta)'
        return (
            f"No encontré al cliente *{name}* en el sistema.\n"
            f"Por favor envíame su {doc_hint} para registrarlo."
        )

    try:
        new_customer = pos.create_customer(
            name=name.upper(),
            document_number=doc_number,
            document_type=doc_type,
            email=email,
        )
        return new_customer.get('customer') or new_customer
    except PosApiError as e:
        return f"❌ Error al crear cliente: {e}"


# ---------------------------------------------------------------------------
# Formatting helpers
# ---------------------------------------------------------------------------

def _format_partial_preview(extracted: dict) -> str:
    lines = ["📋 *Datos extraídos hasta ahora:*\n"]

    cust = extracted.get('customer', {})
    if cust.get('name'):
        lines.append(f"👤 Cliente: {cust['name']}")
        if cust.get('ruc'):
            lines.append(f"   RUC: {cust['ruc']}")
        if cust.get('email'):
            lines.append(f"   Email: {cust['email']}")

    items = extracted.get('items', [])
    if items:
        lines.append("\n📦 Productos:")
        currency = extracted.get('currency', 'USD')
        symbol = '$' if currency == 'USD' else 'S/.'
        for item in items:
            qty = item.get('quantity', '?')
            unit = item.get('unit', '')
            price = item.get('unit_price', '?')
            lines.append(f"  • {item.get('description', '?')} — {qty} {unit} x {symbol}{price}")

    doc_type = extracted.get('doc_type', 'unknown')
    if doc_type != 'unknown':
        type_label = {'factura': 'Factura', 'boleta': 'Boleta', 'cotizacion': 'Cotización'}
        lines.append(f"\n📄 Documento: {type_label.get(doc_type, doc_type)}")

    if extracted.get('notes'):
        lines.append(f"📝 Obs: {extracted['notes']}")

    return '\n'.join(lines)


def _format_full_preview(extracted: dict) -> str:
    doc_type = extracted.get('doc_type', 'unknown')
    type_label = {
        'factura':    '🧾 FACTURA',
        'boleta':     '🧾 BOLETA DE VENTA',
        'cotizacion': '📄 COTIZACIÓN',
        'guia':       '🚚 GUÍA DE REMISIÓN',
    }
    header = type_label.get(doc_type, '📄 DOCUMENTO')

    cust = extracted.get('customer', {})
    items = extracted.get('items', [])
    currency = extracted.get('currency', 'USD')
    price_includes_igv = extracted.get('price_includes_igv', False)
    symbol = '$' if currency == 'USD' else 'S/.'

    sep = "─────────────────────"
    lines = [
        f"*{header}*",
        sep,
        f"👤 *{cust.get('name', '-').upper()}*",
    ]
    if cust.get('ruc'):
        lines.append(f"   RUC: {cust['ruc']}")
    if cust.get('contact_person'):
        lines.append(f"   Attn: {cust['contact_person']}")
    if cust.get('email'):
        lines.append(f"   ✉️ {cust['email']}")

    lines.append(sep)
    lines.append("📦 *PRODUCTOS*")

    total_base = 0
    for i, item in enumerate(items, 1):
        qty = float(item.get('quantity', 0))
        price = float(item.get('unit_price', 0))
        unit = item.get('unit', '')
        desc = item.get('description', '?')
        line_total = qty * price
        total_base += line_total

        lines.append(f"\n*{i}. {desc}*")
        if item.get('origin'):
            lines.append(f"   Proc: {item['origin']}")
        if item.get('presentation'):
            lines.append(f"   Pres: {item['presentation']}")
        lines.append(f"   {qty:g} {unit} × {symbol}{_fmt_price(price)} = {symbol}{line_total:,.2f}")

    lines.append(sep)

    if price_includes_igv:
        base_display = round(total_base / 1.18, 2)
        igv = round(total_base - base_display, 2)
        total = round(total_base, 2)
    else:
        base_display = total_base
        igv = round(total_base * 0.18, 2)
        total = round(total_base + igv, 2)

    lines.append(f"   Valor venta: {symbol}{base_display:.2f}")
    lines.append(f"   IGV (18%):   {symbol}{igv:.2f}")
    lines.append(f"   *TOTAL:      {symbol}{total:.2f} {currency}*")

    if extracted.get('delivery'):
        lines.append(sep)
        lines.append(f"🚚 {extracted['delivery']}")
    if extracted.get('payment_terms'):
        lines.append(f"💳 {extracted['payment_terms']}")
    if extracted.get('notes'):
        lines.append(f"📝 Obs: {extracted['notes']}")

    return '\n'.join(lines)


def _format_missing(missing: list) -> str:
    labels = {
        'customer_name':  '👤 Nombre del cliente',
        'customer_ruc':   '🔢 RUC del cliente (requerido para factura)',
        'customer_doc':   '🔢 RUC o DNI del cliente',
        'customer_email': '📧 Correo del cliente (para envío de PDF)',
        'items':          '📦 Descripción de productos',
        'quantity':       '🔢 Cantidad del producto',
        'unit_price':     '💰 Precio unitario',
        'doc_type':       '📄 Tipo de documento (¿factura o boleta?)',
        'guia_reason':    '📋 Motivo: venta, compra, traslado o recojo',
        'guia_receiver':  '👤 Nombre/RUC del destinatario',
        'guia_supplier':  '🏢 Nombre y RUC del proveedor',
        'guia_establishment': '🏬 Código SUNAT del local de partida y del de llegada (el principal es 0000)',
        'guia_district':  '📍 Distrito, provincia y departamento de cada dirección (ej: Ate - Lima - Lima)',
        'guia_driver':    '🚗 Datos del conductor (nombre, DNI, licencia)',
        'guia_vehicle':   '🔑 Placa del vehículo',
        'guia_addresses': '📍 Dirección de partida y llegada',
        'guia_weight':    '⚖️ Peso total de los bienes (KG)',
        'guia_date':      '📅 Fecha de traslado',
    }
    items = [f"  • {labels.get(f, f)}" for f in missing]
    return "⚠️ *Falta información:*\n" + '\n'.join(items) + "\n\nPor favor envíame los datos que faltan."


# ---------------------------------------------------------------------------
# Price helpers
# ---------------------------------------------------------------------------

def _to_cents(price, includes_igv: bool) -> int:
    price = float(price)
    if includes_igv:
        return round(price * 100)
    else:
        return round(price * 1.18 * 100)


def _build_product_name(item: dict) -> str:
    parts = [item.get('description', 'Producto')]
    if item.get('origin'):
        parts.append(f"PROC. {item['origin']}")
    if item.get('presentation'):
        parts.append(item['presentation'])
    return ' - '.join(parts)


# ---------------------------------------------------------------------------
# Cotización flow
# ---------------------------------------------------------------------------

_COMPANY_NAME  = "NEGOCIOS MULTIPLES LICHAN S.A.C."
_COMPANY_RUC   = "20607960225"
_COMPANY_TEL   = "960113935"
_COMPANY_EMAIL = "negocios.lichan@outlook.com"


def _next_cotizacion_number() -> str:
    """Atomically increment SSM counter and return COT-YYYY-NNN."""
    ssm        = boto3.client('ssm', region_name='us-west-2')
    param_name = f"{os.environ['SSM_PREFIX']}/cotizacion_counter"
    try:
        resp = ssm.get_parameter(Name=param_name)
        n = int(resp['Parameter']['Value']) + 1
    except ssm.exceptions.ParameterNotFound:
        n = 1
    ssm.put_parameter(Name=param_name, Value=str(n), Type='String', Overwrite=True)
    return f"COT-{datetime.now().year}-{n:03d}"


def _handle_cotizacion_confirmed(phone, session, sessions, wa, config):
    """Dad confirmed cotización data → assign number, show email preview."""
    cot_number = _next_cotizacion_number()
    session.last_cot_number = cot_number
    session.last_email = session.extracted.get('customer', {}).get('email')

    customer_email = session.last_email

    if not customer_email:
        sessions.clear(phone)
        wa.send_text(phone,
            f"✅ Cotización *{cot_number}* confirmada.\n\n"
            "No hay email del cliente registrado. Puedes reenviar el texto directamente.")
        return

    session.state = 'email_preview'
    sessions.save(session)
    wa.send_text(phone, _format_email_preview(session.extracted, cot_number))


def _handle_send_cotizacion_email(phone, session, sessions, wa, config):
    """Dad confirmed email preview → generate PDF and send via SES."""
    from cotizacion_pdf import generate_cotizacion_pdf
    from email_client import send_cotizacion_email

    extracted  = session.extracted
    cot_number = session.last_cot_number
    to_email   = session.last_email

    if not to_email or not cot_number:
        wa.send_text(phone, "❌ No hay email o número de cotización disponible.")
        sessions.clear(phone)
        return

    wa.send_text(phone, "⏳ Generando PDF y enviando...")

    try:
        pdf_bytes    = generate_cotizacion_pdf(extracted, cot_number)
        pdf_filename = f"{cot_number}.pdf"
        cust_name    = extracted.get('customer', {}).get('name', 'Cliente').upper()
        subject      = f"Cotización {cot_number} | {cust_name}"

        ok = send_cotizacion_email(
            to_email=to_email,
            subject=subject,
            body_text="",
            pdf_bytes=pdf_bytes,
            pdf_filename=pdf_filename,
            ssm_prefix=os.environ['SSM_PREFIX'],
            extracted=extracted,
            cot_number=cot_number,
        )
        if ok:
            wa.send_text(phone, f"✅ Cotización *{cot_number}* enviada a *{to_email}*")
        else:
            wa.send_text(phone, "❌ No se pudo enviar el email. Intenta de nuevo.")
    except Exception as e:
        logger.exception(f"Error sending cotizacion email: {e}")
        wa.send_text(phone, "❌ Error al generar o enviar la cotización.")
    finally:
        sessions.clear(phone)


# ---------------------------------------------------------------------------
# Cotización formatters
# ---------------------------------------------------------------------------

def _format_cotizacion_preview(extracted: dict) -> str:
    """WhatsApp message 1 — cotización data preview before dad confirms."""
    cust      = extracted.get('customer', {})
    items     = extracted.get('items', [])
    currency  = extracted.get('currency', 'PEN')
    inc_igv   = extracted.get('price_includes_igv', False)
    symbol    = '$' if currency == 'USD' else 'S/.'
    contact   = extracted.get('contact_persons') or cust.get('contact_person', '')
    validity  = extracted.get('validity_days')

    sep = "─────────────────────"
    lines = [
        f"*📄 COTIZACIÓN*",
        f"*{_COMPANY_NAME}*",
        sep,
        f"*Para:* {cust.get('name', '').upper()}",
    ]
    if cust.get('ruc'):
        lines.append(f"*RUC:* {cust['ruc']}")
    if contact:
        lines.append(f"*Attn:* {contact}")
    if cust.get('email'):
        lines.append(f"*Email:* {cust['email']}")

    fecha_line = f"*Fecha:* {datetime.now().strftime('%d/%m/%Y')}"
    if validity:
        fecha_line += f"  |  *Válido:* {validity} días"
    lines += [fecha_line,
        sep,
        "*PRODUCTOS*",
    ]

    total_base = 0.0
    for i, item in enumerate(items, 1):
        qty   = float(item.get('quantity', 0))
        price = float(item.get('unit_price', 0))
        line  = qty * price
        total_base += line
        lines.append(f"\n*{i}. {item.get('description', '?')}*")
        if item.get('origin'):
            lines.append(f"   Proc: {item['origin']}")
        if item.get('presentation'):
            lines.append(f"   Pres: {item['presentation']}")
        lines.append(f"   {qty:g} {item.get('unit','')} × {symbol}{_fmt_price(price)} = {symbol}{line:,.2f}")

    lines.append(sep)

    if inc_igv:
        base_display = round(total_base / 1.18, 2)
        igv   = round(total_base - base_display, 2)
        total = total_base
    else:
        base_display = total_base
        igv   = round(total_base * 0.18, 2)
        total = round(total_base + igv, 2)

    lines += [
        f"   Subtotal:     {symbol}{base_display:,.2f}",
        f"   I.G.V. (18%): {symbol}{igv:,.2f}",
        f"   *TOTAL:       {symbol}{total:,.2f} {currency}*",
        sep,
    ]

    global_origin = extracted.get('global_origin') or (items[0].get('origin') if items else None)
    if global_origin:
        lines.append(f"📦 Procedencia: {global_origin}")
    if extracted.get('delivery'):
        lines.append(f"🚚 Entrega: {extracted['delivery']}")
    payment = extracted.get('payment_detail') or extracted.get('payment_terms')
    if payment:
        lines.append(f"💳 Pago: {payment}")

    no_pres = [i.get('description', '?') for i in items if not i.get('presentation')]
    if no_pres:
        lines.append("")
        for desc in no_pres:
            lines.append(f"⚠️ _Sin presentación: {desc}_")

    return '\n'.join(lines)


def _format_email_preview(extracted: dict, cot_number: str) -> str:
    """WhatsApp message 2 — full email preview before sending to client."""
    cust      = extracted.get('customer', {})
    items     = extracted.get('items', [])
    currency  = extracted.get('currency', 'PEN')
    inc_igv   = extracted.get('price_includes_igv', False)
    symbol    = '$' if currency == 'USD' else 'S/.'
    contact   = extracted.get('contact_persons') or cust.get('contact_person')
    validity  = extracted.get('validity_days')
    to_email  = cust.get('email', '')
    cust_name = cust.get('name', '').upper()
    greeting  = f"Estimado/a {contact}" if contact else f"Estimados {cust_name}"

    total_base = sum(float(i.get('quantity', 0)) * float(i.get('unit_price', 0)) for i in items)
    if inc_igv:
        base_display = round(total_base / 1.18, 2)
        igv   = round(total_base - base_display, 2)
        total = total_base
    else:
        base_display = total_base
        igv   = round(total_base * 0.18, 2)
        total = round(total_base + igv, 2)

    sep = "─────────────────────"
    lines = [
        "📧 *Vista previa del email:*",
        sep,
        f"*Para:* {to_email}",
        f"*Asunto:* {cot_number} | {cust_name}",
        sep,
        f"{greeting},",
        "",
        "Por medio del presente le hacemos llegar nuestra",
        "cotización por los productos solicitados:",
        "",
        "*PRODUCTOS:*",
    ]

    for item in items:
        qty   = float(item.get('quantity', 0))
        price = float(item.get('unit_price', 0))
        line  = qty * price
        lines.append(
            f"  • {item.get('description','?')} — "
            f"{qty:g} {item.get('unit','')} × {symbol}{_fmt_price(price)} = {symbol}{line:,.2f}"
        )

    lines += [
        "",
        f"  Subtotal:     {symbol}{base_display:,.2f}",
        f"  I.G.V. (18%): {symbol}{igv:,.2f}",
        f"  *TOTAL:       {symbol}{total:,.2f} {currency}*",
        "",
        "*Condiciones Comerciales:*",
    ]

    global_origin = extracted.get('global_origin') or (items[0].get('origin') if items else None)
    if global_origin:
        lines.append(f"  Procedencia:   {global_origin}")
    if extracted.get('delivery'):
        lines.append(f"  Entrega:       {extracted['delivery']}")
    payment = extracted.get('payment_detail') or extracted.get('payment_terms')
    if payment:
        lines.append(f"  Forma de pago: {payment}")
    if validity:
        lines.append(f"  Validez:       {validity} días")

    lines += [
        "",
        "_Adjunto encontrará el documento formal en PDF._",
        "Quedamos atentos a su confirmación.",
        "",
        "Saludos cordiales,",
        f"*{_COMPANY_NAME}*",
        f"RUC: {_COMPANY_RUC}  |  Tel: {_COMPANY_TEL}",
        _COMPANY_EMAIL,
        sep,
        f"¿Enviar este email a *{to_email}*?",
        "Responde *sí* o *no*  |  _Escribe *0* para cancelar._",
    ]

    return '\n'.join(lines)


# ---------------------------------------------------------------------------
# Orden de Compra flow
# ---------------------------------------------------------------------------

def _next_oc_number() -> str:
    """Atomically increment SSM counter and return OC-YYYY-NNNN."""
    ssm        = boto3.client('ssm', region_name='us-west-2')
    param_name = f"{os.environ['SSM_PREFIX']}/oc_counter"
    try:
        resp = ssm.get_parameter(Name=param_name)
        n = int(resp['Parameter']['Value']) + 1
    except ssm.exceptions.ParameterNotFound:
        n = 1
    ssm.put_parameter(Name=param_name, Value=str(n), Type='String', Overwrite=True)
    return f"OC-{datetime.now().year}-{n:04d}"


def _format_orden_compra_preview(extracted: dict) -> str:
    """WhatsApp preview before dad confirms the OC."""
    supplier  = extracted.get('customer', {})
    items     = extracted.get('items', [])
    currency  = extracted.get('currency', 'USD')
    inc_igv   = extracted.get('price_includes_igv', False)
    symbol    = '$' if currency == 'USD' else 'S/.'

    sep = "─────────────────────"
    lines = [
        "*🛒 ORDEN DE COMPRA*",
        f"*{_COMPANY_NAME}*",
        sep,
        f"*Proveedor:* {(supplier.get('name') or '-').upper()}",
    ]
    if supplier.get('ruc'):
        lines.append(f"*RUC:* {supplier['ruc']}")
    if supplier.get('email'):
        lines.append(f"*Email:* {supplier['email']}")

    payment = extracted.get('payment_detail') or extracted.get('payment_terms')
    if payment:
        lines.append(f"*Pago:* {payment}")
    delivery = extracted.get('delivery')
    if delivery:
        lines.append(f"*Entrega:* {delivery}")
    delivery_date = extracted.get('delivery_date')
    if delivery_date:
        lines.append(f"*Fecha entrega:* {delivery_date}")

    lines += [sep, "*PRODUCTOS*"]

    total_base = 0.0
    for i, item in enumerate(items, 1):
        qty   = float(item.get('quantity', 0))
        price = float(item.get('unit_price', 0))
        line  = qty * price
        total_base += line
        desc = item.get('description', '?')
        sku  = item.get('sku') or ''
        lines.append(f"\n*{i}. {desc}*" + (f" [{sku}]" if sku else ""))
        lines.append(f"   {qty:g} {item.get('unit','')} × {symbol}{_fmt_price(price)} = {symbol}{line:,.2f}")

    lines.append(sep)

    if inc_igv:
        base_display = round(total_base / 1.18, 2)
        igv   = round(total_base - base_display, 2)
        total = total_base
    else:
        base_display = total_base
        igv   = round(total_base * 0.18, 2)
        total = round(total_base + igv, 2)

    lines += [
        f"   Subtotal:     {symbol}{base_display:,.2f}",
        f"   I.G.V. (18%): {symbol}{igv:,.2f}",
        f"   *TOTAL:       {symbol}{total:,.2f} {currency}*",
    ]
    return '\n'.join(lines)


def _handle_orden_compra_confirmed(phone, session, sessions, wa, config):
    """Dad confirmed OC data → assign number, show email preview or finish."""
    oc_number = _next_oc_number()
    session.last_cot_number = oc_number   # reuse field
    session.last_email      = session.extracted.get('customer', {}).get('email')

    supplier_email = session.last_email
    if not supplier_email:
        sessions.clear(phone)
        wa.send_text(phone,
            f"✅ Orden de Compra *{oc_number}* confirmada.\n\n"
            "No hay email del proveedor registrado. Puedes reenviar el PDF manualmente.")
        return

    session.state = 'oc_email_preview'
    sessions.save(session)

    supplier  = session.extracted.get('customer', {})
    cust_name = (supplier.get('name') or 'Proveedor').upper()
    sep = "─────────────────────"
    lines = [
        "📧 *Vista previa del email:*",
        sep,
        f"*Para:* {supplier_email}",
        f"*Asunto:* Orden de Compra {oc_number} | {_COMPANY_NAME}",
        sep,
        f"Estimados {cust_name},",
        "",
        f"Adjunto encontrará nuestra Orden de Compra *{oc_number}*.",
        "Por favor confirmar recepción y fecha de despacho.",
        "",
        "Saludos cordiales,",
        f"*{_COMPANY_NAME}*",
        f"RUC: {_COMPANY_RUC}  |  Tel: {_COMPANY_TEL}",
        _COMPANY_EMAIL,
        sep,
        f"¿Enviar este email a *{supplier_email}*?",
        "Responde *sí* o *no*  |  _Escribe *0* para cancelar._",
    ]
    wa.send_text(phone, '\n'.join(lines))


def _handle_send_orden_compra_email(phone, session, sessions, wa, config):
    """Dad confirmed email → generate PDF and send to supplier via Graph API."""
    from orden_compra_pdf import generate_orden_compra_pdf
    from email_client import send_orden_compra_email

    extracted  = session.extracted
    oc_number  = session.last_cot_number
    to_email   = session.last_email

    if not to_email or not oc_number:
        wa.send_text(phone, "❌ No hay email o número de OC disponible.")
        sessions.clear(phone)
        return

    wa.send_text(phone, "⏳ Generando PDF y enviando...")

    try:
        pdf_bytes    = generate_orden_compra_pdf(extracted, oc_number)
        pdf_filename = f"{oc_number}.pdf"
        supplier     = extracted.get('customer', {})
        cust_name    = (supplier.get('name') or 'Proveedor').upper()
        subject      = f"Orden de Compra {oc_number} | {_COMPANY_NAME}"

        ok = send_orden_compra_email(
            to_email=to_email,
            subject=subject,
            pdf_bytes=pdf_bytes,
            pdf_filename=pdf_filename,
            ssm_prefix=os.environ['SSM_PREFIX'],
            extracted=extracted,
            oc_number=oc_number,
        )
        if ok:
            wa.send_text(phone, f"✅ Orden de Compra *{oc_number}* enviada a *{to_email}*")
        else:
            wa.send_text(phone, "❌ No se pudo enviar el email. Intenta de nuevo.")
    except Exception as e:
        logger.exception(f"Error sending OC email: {e}")
        wa.send_text(phone, "❌ Error al generar o enviar la orden de compra.")
    finally:
        sessions.clear(phone)


def _build_email_body(extracted: dict, cot_number: str) -> str:
    """Plain text email body (email client fallback / screen reader friendly)."""
    cust      = extracted.get('customer', {})
    items     = extracted.get('items', [])
    currency  = extracted.get('currency', 'PEN')
    inc_igv   = extracted.get('price_includes_igv', False)
    symbol    = '$' if currency == 'USD' else 'S/.'
    contact   = extracted.get('contact_persons') or cust.get('contact_person')
    validity  = extracted.get('validity_days')
    greeting  = f"Estimado/a {contact}" if contact else f"Estimados {cust.get('name', '').upper()}"

    total_base = sum(float(i.get('quantity', 0)) * float(i.get('unit_price', 0)) for i in items)
    if inc_igv:
        base_display = round(total_base / 1.18, 2)
        igv   = round(total_base - base_display, 2)
        total = total_base
    else:
        base_display = total_base
        igv   = round(total_base * 0.18, 2)
        total = round(total_base + igv, 2)

    lines = [
        f"{greeting},",
        "",
        "Por medio del presente le hacemos llegar nuestra cotización por los productos solicitados:",
        "",
        "DETALLE DE PRODUCTOS:",
        "-" * 55,
    ]
    for item in items:
        qty   = float(item.get('quantity', 0))
        price = float(item.get('unit_price', 0))
        desc  = item.get('description', '?')
        if item.get('presentation'):
            desc += f" ({item['presentation']})"
        lines += [
            f"  {desc}",
            f"  {qty:g} {item.get('unit','')} x {symbol}{_fmt_price(price)} = {symbol}{qty*price:,.2f}",
        ]
        if item.get('origin'):
            lines.append(f"  Procedencia: {item['origin']}")
        lines.append("")

    lines += [
        "-" * 55,
        f"  SUBTOTAL:      {symbol}{base_display:,.2f}",
        f"  I.G.V. (18%):  {symbol}{igv:,.2f}",
        f"  TOTAL A PAGAR: {symbol}{total:,.2f} {currency}",
        "-" * 55,
        "",
        "CONDICIONES COMERCIALES:",
    ]

    global_origin = extracted.get('global_origin') or (items[0].get('origin') if items else None)
    if global_origin:
        lines.append(f"  Procedencia:   {global_origin}")
    if extracted.get('delivery'):
        lines.append(f"  Entrega:       {extracted['delivery']}")
    payment = extracted.get('payment_detail') or extracted.get('payment_terms')
    if payment:
        lines.append(f"  Forma de pago: {payment}")
    if validity:
        lines.append(f"  Validez:       {validity} días calendario")

    lines += [
        "",
        "Adjunto encontrará el documento formal en PDF.",
        "Quedamos atentos a su confirmación para generar la orden correspondiente.",
        "",
        "Saludos cordiales,",
        "",
        _COMPANY_NAME,
        f"RUC: {_COMPANY_RUC}",
        f"Telf: {_COMPANY_TEL}",
        _COMPANY_EMAIL,
    ]
    return '\n'.join(lines)
