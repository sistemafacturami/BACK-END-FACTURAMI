"""
FACTURAMI - Confirmación de Compras: Mensaje Receptor Electrónico v4.4 (Tipos 05, 06 y 07).
============================================================================================
Permite al contribuyente receptor:
  1. Parsear el XML de una factura/comprobante enviado por un proveedor.
  2. Generar el XML oficial <MensajeReceptor> conforme a MensajeReceptor_V4.4.xsd:
       - Mensaje 1 -> Consecutivo tipo 05 (Aceptado)
       - Mensaje 2 -> Consecutivo tipo 06 (Aceptado Parcialmente)
       - Mensaje 3 -> Consecutivo tipo 07 (Rechazado)
  3. Firmar digitalmente con XAdES-EPES (.p12 de la empresa) y enviarlo a Hacienda.
  4. Consultar el estado de validación en Hacienda (clave-consecutivoReceptor).
"""
import re
import uuid
from datetime import datetime, timezone, timedelta
import xml.etree.ElementTree as ET

import db as database
import services.secret_store as secret_store
from services.fe_clave_service import generar_consecutivo
from services.fe_signer_service import sign_xml_xades_bes
from services.fe_hacienda_service import get_hacienda_token, send_to_hacienda, check_hacienda_status

MR_NAMESPACE = 'https://cdn.comprobanteselectronicos.go.cr/xml-schemas/v4.4/mensajeReceptor'

MENSAJE_TO_TIPO = {
    '1': ('05', 'consec_mr_aceptado', 'Aceptado'),
    '2': ('06', 'consec_mr_parcial', 'Aceptado Parcialmente'),
    '3': ('07', 'consec_mr_rechazado', 'Rechazado'),
}

CONDICIONES_IMPUESTO = {
    '01': 'Genera crédito IVA',
    '02': 'Genera crédito parcial del IVA',
    '03': 'Bienes de capital',
    '04': 'Gasto corriente no genera crédito',
    '05': 'Proporcionalidad',
}


class ReceptorError(ValueError):
    pass


def _local(tag: str) -> str:
    return tag.split('}', 1)[1] if '}' in tag else tag


def _find_child(elem, name: str):
    if elem is None:
        return None
    for ch in elem:
        if _local(ch.tag) == name:
            return ch
    return None


def _text(elem, *path) -> str:
    cur = elem
    for p in path:
        cur = _find_child(cur, p)
        if cur is None:
            return ''
    return (cur.text or '').strip()


def _fmt_dec(val, decimals=2) -> str:
    return f"{float(val or 0.0):.{decimals}f}"


def parse_supplier_xml(xml_content: str) -> dict:
    """Extrae los campos fiscales relevantes del XML enviado por el proveedor (v4.3 o v4.4)."""
    raw = str(xml_content or '').strip()
    if not raw:
        raise ReceptorError("El contenido XML del proveedor está vacío")
    try:
        root = ET.fromstring(raw.encode('utf-8'))
    except Exception as e:
        raise ReceptorError(f"XML del proveedor mal formado: {e}")

    clave = re.sub(r'\D', '', _text(root, 'Clave'))
    if len(clave) != 50:
        raise ReceptorError(f"El XML no contiene una Clave numérica válida de 50 dígitos (encontrado: {len(clave)})")

    emisor = _find_child(root, 'Emisor')
    receptor = _find_child(root, 'Receptor')
    resumen = _find_child(root, 'ResumenFactura')

    emisor_id = re.sub(r'\D', '', _text(emisor, 'Identificacion', 'Numero'))
    emisor_tipo = _text(emisor, 'Identificacion', 'Tipo') or '02'
    emisor_nombre = _text(emisor, 'Nombre')
    receptor_id = re.sub(r'\D', '', _text(receptor, 'Identificacion', 'Numero'))
    receptor_nombre = _text(receptor, 'Nombre')

    moneda = _text(resumen, 'CodigoTipoMoneda', 'CodigoMoneda') or 'CRC'
    total_impuesto = float(_text(resumen, 'TotalImpuesto') or 0.0)
    total_comprobante = float(_text(resumen, 'TotalComprobante') or 0.0)
    fecha_emision = _text(root, 'FechaEmision') or datetime.now(timezone(timedelta(hours=-6))).strftime('%Y-%m-%dT%H:%M:%S-06:00')

    return {
        'clave': clave,
        'consecutivo_proveedor': _text(root, 'NumeroConsecutivo'),
        'fecha_emision': fecha_emision,
        'emisor_nombre': emisor_nombre,
        'emisor_tipo_id': emisor_tipo,
        'emisor_identificacion': emisor_id,
        'receptor_nombre': receptor_nombre,
        'receptor_identificacion': receptor_id,
        'moneda': moneda,
        'monto_total_impuesto': round(total_impuesto, 2),
        'total_factura': round(total_comprobante, 2),
    }


def generate_mensaje_receptor_xml(
    clave: str,
    emisor_identificacion: str,
    fecha_emision_doc: str,
    mensaje: str,
    total_factura: float,
    receptor_identificacion: str,
    consecutivo_receptor: str,
    detalle_mensaje: str = '',
    monto_total_impuesto: float = 0.0,
    codigo_actividad: str = '',
    condicion_impuesto: str = '01',
    monto_impuesto_acreditar: float = None,
    monto_gasto_aplicable: float = None,
) -> str:
    """Construye el XML oficial <MensajeReceptor> conforme al esquema XSD v4.4."""
    if len(re.sub(r'\D', '', str(clave or ''))) != 50:
        raise ReceptorError("La clave del comprobante del proveedor debe tener 50 dígitos")
    if str(mensaje) not in MENSAJE_TO_TIPO:
        raise ReceptorError("Mensaje inválido (use 1=Aceptado, 2=Aceptado Parcialmente, 3=Rechazado)")

    root = ET.Element('MensajeReceptor', {
        'xmlns': MR_NAMESPACE,
        'xmlns:ds': 'http://www.w3.org/2000/09/xmldsig#',
        'xmlns:xsd': 'http://www.w3.org/2001/XMLSchema',
        'xmlns:xsi': 'http://www.w3.org/2001/XMLSchema-instance',
    })

    def add(tag, val):
        if val is not None and str(val).strip() != '':
            el = ET.SubElement(root, tag)
            el.text = str(val).strip()

    # Secuencia exacta de MensajeReceptor_V4.4.xsd
    add('Clave', re.sub(r'\D', '', str(clave)))
    add('NumeroCedulaEmisor', re.sub(r'\D', '', str(emisor_identificacion)))
    add('FechaEmisionDoc', str(fecha_emision_doc))
    add('Mensaje', str(mensaje))
    if detalle_mensaje:
        add('DetalleMensaje', str(detalle_mensaje)[:160])
    if float(monto_total_impuesto or 0.0) > 0:
        add('MontoTotalImpuesto', _fmt_dec(monto_total_impuesto, 2))
    if codigo_actividad:
        add('CodigoActividad', str(codigo_actividad).strip()[:6])
    if str(mensaje) in ('1', '2') and condicion_impuesto in CONDICIONES_IMPUESTO:
        add('CondicionImpuesto', str(condicion_impuesto))
    if monto_impuesto_acreditar is not None and float(monto_impuesto_acreditar) > 0:
        add('MontoTotalImpuestoAcreditar', _fmt_dec(monto_impuesto_acreditar, 2))
    if monto_gasto_aplicable is not None and float(monto_gasto_aplicable) > 0:
        add('MontoTotalDeGastoAplicable', _fmt_dec(monto_gasto_aplicable, 2))
    add('TotalFactura', _fmt_dec(total_factura, 2))
    add('NumeroCedulaReceptor', re.sub(r'\D', '', str(receptor_identificacion)))
    add('NumeroConsecutivoReceptor', str(consecutivo_receptor))

    return '<?xml version="1.0" encoding="utf-8"?>\n' + ET.tostring(root, encoding='utf-8').decode('utf-8')


def emitir_mensaje_receptor(company_id: str, body: dict, actor: str, db_path=None) -> dict:
    """Genera, firma y envía a Hacienda un Mensaje Receptor (05/06/07) para una factura de compra."""
    cid = str(company_id or '').strip()
    if not cid:
        raise ReceptorError("company_id es requerido")

    # Si viene xml_proveedor, parsear primero y permitir overrides del body
    parsed = {}
    if body.get('xml_proveedor'):
        parsed = parse_supplier_xml(body['xml_proveedor'])

    clave = re.sub(r'\D', '', str(body.get('clave') or parsed.get('clave') or ''))
    if len(clave) != 50:
        raise ReceptorError("Clave numérica de 50 dígitos del proveedor es requerida")

    emisor_id = re.sub(r'\D', '', str(body.get('emisor_identificacion') or parsed.get('emisor_identificacion') or ''))
    if not emisor_id:
        raise ReceptorError("Identificación del emisor (proveedor) es requerida")

    emisor_tipo = str(body.get('emisor_tipo_id') or parsed.get('emisor_tipo_id') or '02').strip()
    emisor_nombre = str(body.get('emisor_nombre') or parsed.get('emisor_nombre') or 'Proveedor').strip()
    consec_prov = str(body.get('consecutivo_proveedor') or parsed.get('consecutivo_proveedor') or '').strip()
    fecha_doc = str(body.get('fecha_emision_doc') or parsed.get('fecha_emision') or datetime.now(timezone(timedelta(hours=-6))).strftime('%Y-%m-%dT%H:%M:%S-06:00')).strip()
    moneda = str(body.get('moneda') or parsed.get('moneda') or 'CRC').strip().upper()

    mensaje = str(body.get('mensaje') or '1').strip()
    if mensaje not in MENSAJE_TO_TIPO:
        raise ReceptorError("Mensaje inválido: use 1 (Aceptado), 2 (Aceptado Parcialmente) o 3 (Rechazado)")

    tipo_mr, consec_col, msg_default = MENSAJE_TO_TIPO[mensaje]
    detalle = str(body.get('detalle_mensaje') or msg_default).strip()[:160]
    cond_imp = str(body.get('condicion_impuesto') or '01').strip()
    if cond_imp not in CONDICIONES_IMPUESTO:
        raise ReceptorError(f"Condición de impuesto '{cond_imp}' inválida")

    monto_imp = round(float(body.get('monto_total_impuesto') if body.get('monto_total_impuesto') is not None else parsed.get('monto_total_impuesto', 0.0)), 2)
    total_fac = round(float(body.get('total_factura') if body.get('total_factura') is not None else parsed.get('total_factura', 0.0)), 2)
    if total_fac <= 0:
        raise ReceptorError("El total de la factura debe ser mayor a cero")

    monto_acred = body.get('monto_impuesto_acreditar')
    if monto_acred is None and mensaje in ('1', '2') and cond_imp in ('01', '02', '03', '05') and monto_imp > 0:
        monto_acred = monto_imp
    monto_acred = round(float(monto_acred or 0.0), 2)

    monto_gasto = body.get('monto_gasto_aplicable')
    if monto_gasto is None and mensaje in ('1', '2'):
        monto_gasto = round(max(0.0, total_fac - monto_imp), 2)
    monto_gasto = round(float(monto_gasto or 0.0), 2)

    rec_id = str(uuid.uuid4())
    cr_now = datetime.now(timezone(timedelta(hours=-6))).strftime('%Y-%m-%dT%H:%M:%S-06:00')

    with database.get_db(db_path) as conn:
        if not conn.in_transaction:
            try:
                conn.execute("BEGIN IMMEDIATE")
            except Exception:
                pass

        fe_cfg = dict(conn.execute("SELECT * FROM company_fe_settings WHERE company_id = ?", (cid,)).fetchone() or {})
        cli = dict(conn.execute("SELECT * FROM clientes WHERE id = ?", (cid,)).fetchone() or {})
        receptor_ced = re.sub(r'\D', '', str(fe_cfg.get('identificacion') or cli.get('id') or cid))
        receptor_tipo = str(fe_cfg.get('tipo_identificacion') or '01').strip()
        cod_act = str(fe_cfg.get('actividad_principal') or cli.get('actividad') or '').strip()

        term = conn.execute(
            "SELECT * FROM company_terminals WHERE company_id = ? AND activo = 1 ORDER BY codigo_sucursal, codigo_terminal LIMIT 1",
            (cid,)
        ).fetchone()
        if not term:
            raise ReceptorError("La empresa no tiene una terminal de facturación activa")
        term = dict(term)
        siguiente = int(term.get(consec_col) or 0) + 1
        consecutivo_mr = generar_consecutivo(term['codigo_sucursal'], term['codigo_terminal'], tipo_mr, siguiente)

        conn.execute(f"UPDATE company_terminals SET {consec_col} = ? WHERE id = ?", (siguiente, term['id']))

        xml_crudo = generate_mensaje_receptor_xml(
            clave=clave,
            emisor_identificacion=emisor_id,
            fecha_emision_doc=fecha_doc,
            mensaje=mensaje,
            total_factura=total_fac,
            receptor_identificacion=receptor_ced,
            consecutivo_receptor=consecutivo_mr,
            detalle_mensaje=detalle,
            monto_total_impuesto=monto_imp,
            codigo_actividad=cod_act,
            condicion_impuesto=cond_imp,
            monto_impuesto_acreditar=monto_acred if monto_acred > 0 else None,
            monto_gasto_aplicable=monto_gasto if monto_gasto > 0 else None,
        )

        xml_firmado = xml_crudo
        if fe_cfg.get('has_cert_file') and fe_cfg.get('cert_file_enc') and fe_cfg.get('cert_pin_enc') and secret_store.is_configured():
            p12 = secret_store.decrypt(cid, fe_cfg['cert_file_enc'])
            pin = secret_store.decrypt(cid, fe_cfg['cert_pin_enc']).decode('utf-8')
            xml_firmado = sign_xml_xades_bes(xml_crudo, p12, pin)

        estado_mh = 'generado'
        msg_mh = ''
        ambiente = fe_cfg.get('ambiente_hacienda', 'stag')
        h_user = fe_cfg.get('hacienda_username')
        h_pass_enc = fe_cfg.get('hacienda_password_enc')
        if xml_firmado and h_user and h_pass_enc and secret_store.is_configured():
            try:
                h_pass = secret_store.decrypt(cid, h_pass_enc).decode('utf-8')
                token = get_hacienda_token(ambiente, h_user, h_pass)
                resp = send_to_hacienda(
                    ambiente=ambiente,
                    token=token,
                    clave=clave,
                    fecha_emision=cr_now,
                    emisor_tipo=emisor_tipo,
                    emisor_id=emisor_id,
                    receptor_tipo=receptor_tipo,
                    receptor_id=receptor_ced,
                    xml_firmado=xml_firmado,
                    consecutivo_receptor=consecutivo_mr,
                )
                estado_mh = 'enviado'
                msg_mh = resp.get('mensaje', 'Mensaje Receptor enviado a Hacienda')
            except Exception as e_send:
                estado_mh = 'error_comunicacion'
                msg_mh = f"Error enviando Mensaje Receptor: {e_send}"

        conn.execute("""
            INSERT INTO received_documents (
                id, company_id, clave_proveedor, consecutivo_proveedor, emisor_nombre,
                emisor_tipo_id, emisor_identificacion, fecha_emision_doc, moneda,
                monto_total_impuesto, total_factura, mensaje, detalle_mensaje,
                condicion_impuesto, monto_impuesto_acreditar, monto_gasto_aplicable,
                tipo_mr, consecutivo_receptor, estado_hacienda, hacienda_mensaje,
                xml_mr_firmado, usuario_creacion
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            rec_id, cid, clave, consec_prov, emisor_nombre,
            emisor_tipo, emisor_id, fecha_doc, moneda,
            monto_imp, total_fac, mensaje, detalle,
            cond_imp, monto_acred, monto_gasto,
            tipo_mr, consecutivo_mr, estado_mh, msg_mh,
            xml_firmado, actor
        ))

        database.insert_audit_log(conn, 'ventas_mensaje_receptor_emit', actor, 'received_document', rec_id, {
            'clave_proveedor': clave, 'consecutivo_receptor': consecutivo_mr,
            'mensaje': mensaje, 'tipo_mr': tipo_mr, 'total': total_fac, 'estado': estado_mh
        })

        row = conn.execute("SELECT * FROM received_documents WHERE id = ?", (rec_id,)).fetchone()
        return dict(row)


def list_received_documents(company_id: str, limit: int = 50, db_path=None) -> list:
    cid = str(company_id or '').strip()
    limit = max(1, min(int(limit or 50), 200))
    with database.get_db(db_path) as conn:
        rows = conn.execute("""
            SELECT id, company_id, clave_proveedor, consecutivo_proveedor, emisor_nombre,
                   emisor_identificacion, fecha_emision_doc, moneda, monto_total_impuesto,
                   total_factura, mensaje, detalle_mensaje, condicion_impuesto,
                   tipo_mr, consecutivo_receptor, estado_hacienda, hacienda_mensaje, created_at
            FROM received_documents
            WHERE company_id = ?
            ORDER BY created_at DESC
            LIMIT ?
        """, (cid, limit)).fetchall()
    return [dict(r) for r in rows]


def sync_received_document_status(company_id: str, rec_id: str, actor: str, db_path=None) -> dict:
    cid = str(company_id or '').strip()
    with database.get_db(db_path) as conn:
        row = conn.execute("SELECT * FROM received_documents WHERE id = ? AND company_id = ?", (rec_id, cid)).fetchone()
        if not row:
            raise ReceptorError("Confirmación de compra no encontrada")
        rec = dict(row)
        fe_cfg = dict(conn.execute("SELECT * FROM company_fe_settings WHERE company_id = ?", (cid,)).fetchone() or {})

    ambiente = fe_cfg.get('ambiente_hacienda', 'stag')
    token = 'sim-token'
    if fe_cfg.get('hacienda_username') and fe_cfg.get('hacienda_password_enc') and secret_store.is_configured():
        try:
            h_pass = secret_store.decrypt(cid, fe_cfg['hacienda_password_enc']).decode('utf-8')
            token = get_hacienda_token(ambiente, fe_cfg['hacienda_username'], h_pass)
        except Exception:
            pass

    clave_consulta = f"{rec['clave_proveedor']}-{rec['consecutivo_receptor']}"
    resp = check_hacienda_status(ambiente, token, clave_consulta)
    nuevo_estado = resp.get('estado') or rec['estado_hacienda']
    xml_resp = resp.get('xml_respuesta') or rec.get('xml_respuesta_hacienda', '')
    msg = resp.get('mensaje') or rec.get('hacienda_mensaje', '')

    with database.get_db(db_path) as conn:
        conn.execute("""
            UPDATE received_documents
            SET estado_hacienda = ?, hacienda_mensaje = ?, xml_respuesta_hacienda = ?,
                updated_at = datetime('now','localtime')
            WHERE id = ? AND company_id = ?
        """, (nuevo_estado, msg, xml_resp, rec_id, cid))
        database.insert_audit_log(conn, 'ventas_mensaje_receptor_check', actor, 'received_document', rec_id,
                                  {'clave_consulta': clave_consulta, 'nuevo_estado': nuevo_estado})
        updated = conn.execute("SELECT * FROM received_documents WHERE id = ?", (rec_id,)).fetchone()
    return dict(updated)
