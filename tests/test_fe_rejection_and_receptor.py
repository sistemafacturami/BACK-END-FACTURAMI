"""
FACTURAMI - Pruebas de Alerta de Rechazo por Correo + Confirmación de Compras (Mensaje Receptor v4.4).
"""
import os
import shutil
import tempfile
import unittest
import xml.etree.ElementTree as ET
from unittest.mock import patch

os.environ.setdefault('JWT_SECRET_KEY', 'test-jwt-secret-mr-reject-0123456789abcdef')
os.environ.setdefault('N8N_INTERNAL_SECRET', 'test-n8n-secret-mr-reject-0123456789abcdef')
os.environ['FACTURAMI_FE_SECRET_KEY'] = 'test-fe-secret-mr-reject-0123456789abcdefgh'
os.environ['FACTURAMI_FE_SIMULATE_HACIENDA'] = '1'
os.environ['FACTURAMI_MAIL_SIMULATE'] = '1'
os.environ['FACTURAMI_ENABLE_POLLER'] = '0'

from flask_jwt_extended import create_access_token
import db as database
from app import create_app
import services.ventas_service as ventas_service
import services.ventas_config_service as cfg_service
import services.fe_emission_service as emission_service
import services.fe_receptor_service as receptor_service

SUPPLIER_XML = """<?xml version="1.0" encoding="utf-8"?>
<FacturaElectronica xmlns="https://cdn.comprobanteselectronicos.go.cr/xml-schemas/v4.4/facturaElectronica">
  <Clave>50601122600310199988800100001010000000099112345678</Clave>
  <ProveedorSistemas>3101999888</ProveedorSistemas>
  <CodigoActividadEmisor>465100</CodigoActividadEmisor>
  <NumeroConsecutivo>00100001010000000099</NumeroConsecutivo>
  <FechaEmision>2026-12-01T10:00:00-06:00</FechaEmision>
  <Emisor>
    <Nombre>Proveedor Insumos CR S.A.</Nombre>
    <Identificacion><Tipo>02</Tipo><Numero>3101999888</Numero></Identificacion>
  </Emisor>
  <Receptor>
    <Nombre>Luis Eduardo Vargas Medina</Nombre>
    <Identificacion><Tipo>01</Tipo><Numero>504470991</Numero></Identificacion>
  </Receptor>
  <ResumenFactura>
    <CodigoTipoMoneda><CodigoMoneda>CRC</CodigoMoneda><TipoCambio>1.00</TipoCambio></CodigoTipoMoneda>
    <TotalImpuesto>6500.00</TotalImpuesto>
    <TotalComprobante>56500.00</TotalComprobante>
  </ResumenFactura>
</FacturaElectronica>"""

MR_NS = {'mr': 'https://cdn.comprobanteselectronicos.go.cr/xml-schemas/v4.4/mensajeReceptor'}


class TestRejectionAlertAndReceptor(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp(prefix='facturami_mr_')
        self.tmp_db = os.path.join(self.tmp_dir, 'mr.db')
        self.prev_db_path = database.DB_PATH
        database.DB_PATH = self.tmp_db
        database.init_db(self.tmp_db)
        ventas_service.init_ventas_schema(self.tmp_db)
        self.app = create_app()
        self.c = self.app.test_client()

        with database.get_db(self.tmp_db) as conn:
            database.upsert_cuenta(conn, {'username': 'emisor_mr', 'nombre': 'Emisor MR', 'role': 'contador', 'activo': 1})
            database.upsert_cliente(conn, {
                'id': '504470991', 'type': 'PF', 'name': 'Luis Eduardo Vargas Medina', 'mail': 'emisor.alerta@test.cr'
            }, cuenta_id='emisor_mr')
        ventas_service.get_or_init_company_context('504470991', db_path=self.tmp_db)
        with self.app.app_context():
            self.headers = {'Authorization': f"Bearer {create_access_token(identity='emisor_mr')}"}

    def tearDown(self):
        database.DB_PATH = self.prev_db_path
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_01_alerta_por_correo_cuando_hacienda_rechaza(self):
        cfg_service.update_smtp_settings('504470991', {
            'smtp_host': 'smtp.gmail.com', 'smtp_port': 587,
            'smtp_user': 'sistema@test.cr', 'smtp_password': 'secret', 'smtp_enabled': 1
        }, actor='emisor_mr')
        cfg_service.update_hacienda_credentials('504470991', {
            'ambiente': 'stag', 'username': 'u@stag', 'password': 'p'
        }, actor='emisor_mr')

        doc = emission_service.emitir_comprobante('504470991', {
            'tipo_documento': '01',
            'customer_nombre': 'Cliente X',
            'customer_email': 'cliente@x.cr',
            'lineas': [{'descripcion': 'Item', 'codigo_cabys': '8221000000000', 'cantidad': 1, 'precio_unitario': 1000, 'tarifa_iva_codigo': '08'}]
        }, actor='emisor_mr', db_path=self.tmp_db)

        sent_alerts = []

        def fake_tx(to_email, subject, text_body, html_body='', db_path=None):
            sent_alerts.append({'to': to_email, 'subject': subject, 'text': text_body})
            return {'ok': True, 'destinatario': to_email, 'simulado': True}

        fake_reject = {
            'estado': 'rechazado',
            'mensaje': 'Error -400: Código CAByS inválido',
            'xml_respuesta': '<MensajeHacienda><Mensaje>3</Mensaje></MensajeHacienda>'
        }
        with patch('services.fe_emission_service.check_hacienda_status', return_value=fake_reject), \
             patch('services.fe_mail_service.send_transactional_email', side_effect=fake_tx):
            updated = emission_service.sync_hacienda_status('504470991', doc['id'], actor='poller', db_path=self.tmp_db)

        self.assertEqual(updated['estado_comprobante'], 'rechazado')
        self.assertEqual(updated['correo_estado'], 'pendiente_aceptacion')  # NO se envió al cliente
        self.assertEqual(len(sent_alerts), 1)
        self.assertEqual(sent_alerts[0]['to'], 'emisor.alerta@test.cr')
        self.assertIn('RECHAZADO', sent_alerts[0]['subject'])
        self.assertIn('CAByS inválido', sent_alerts[0]['text'])

    def test_02_parse_emitir_y_sincronizar_mensaje_receptor_v44(self):
        # 1. Parsear XML del proveedor vía API
        r_parse = self.c.post('/api/ventas/receptor/parse', headers=self.headers, json={
            'company_id': '504470991',
            'xml_proveedor': SUPPLIER_XML
        })
        self.assertEqual(r_parse.status_code, 200)
        parsed = r_parse.get_json()['data']
        self.assertEqual(parsed['emisor_identificacion'], '3101999888')
        self.assertEqual(parsed['monto_total_impuesto'], 6500.0)
        self.assertEqual(parsed['total_factura'], 56500.0)

        # 2. Emitir Mensaje Receptor tipo 05 (Aceptado) vía API
        r_sub = self.c.post('/api/ventas/receptor/submit', headers=self.headers, json={
            'company_id': '504470991',
            'xml_proveedor': SUPPLIER_XML,
            'mensaje': '1',
            'condicion_impuesto': '01',
            'detalle_mensaje': 'Gasto aceptado conforme'
        })
        self.assertEqual(r_sub.status_code, 200, r_sub.get_json())
        rec = r_sub.get_json()['data']
        self.assertEqual(rec['tipo_mr'], '05')
        self.assertEqual(len(rec['consecutivo_receptor']), 20)
        self.assertEqual(rec['consecutivo_receptor'][8:10], '05')

        # Validar secuencia y namespace del XML MensajeReceptor v4.4
        root = ET.fromstring(rec['xml_mr_firmado'].encode('utf-8'))
        self.assertEqual(root.find('mr:Clave', MR_NS).text, '50601122600310199988800100001010000000099112345678')
        self.assertEqual(root.find('mr:NumeroCedulaEmisor', MR_NS).text, '3101999888')
        self.assertEqual(root.find('mr:Mensaje', MR_NS).text, '1')
        self.assertEqual(root.find('mr:CondicionImpuesto', MR_NS).text, '01')
        self.assertEqual(root.find('mr:TotalFactura', MR_NS).text, '56500.00')
        self.assertEqual(root.find('mr:NumeroCedulaReceptor', MR_NS).text, '504470991')
        self.assertEqual(root.find('mr:NumeroConsecutivoReceptor', MR_NS).text, rec['consecutivo_receptor'])

        # 3. Listar historial y sincronizar estado ante Hacienda
        r_list = self.c.get('/api/ventas/receptor?company_id=504470991', headers=self.headers)
        self.assertEqual(r_list.status_code, 200)
        self.assertEqual(len(r_list.get_json()['data']), 1)

        r_sync = self.c.post(f"/api/ventas/receptor/{rec['id']}/sync-hacienda", headers=self.headers, json={'company_id': '504470991'})
        self.assertEqual(r_sync.status_code, 200)
        self.assertEqual(r_sync.get_json()['data']['estado_hacienda'], 'aceptado')

    def test_03_poller_sincroniza_mensaje_receptor_pendiente(self):
        from services import fe_poller_service as poller_service

        r_sub = self.c.post('/api/ventas/receptor/submit', headers=self.headers, json={
            'company_id': '504470991',
            'xml_proveedor': SUPPLIER_XML,
            'mensaje': '1',
            'condicion_impuesto': '01',
            'detalle_mensaje': 'Compra pendiente de poller'
        })
        self.assertEqual(r_sub.status_code, 200, r_sub.get_json())
        rec = r_sub.get_json()['data']

        # Simular que quedó en estado 'enviado' esperando respuesta de Hacienda
        with database.get_db(self.tmp_db) as conn:
            conn.execute("UPDATE received_documents SET estado_hacienda = 'enviado' WHERE id = ?", (rec['id'],))

        fake_ok = {
            'estado': 'aceptado',
            'mensaje': 'Aceptado por Hacienda (poller MR)',
            'xml_respuesta': '<MensajeHacienda><Mensaje>1</Mensaje></MensajeHacienda>'
        }
        with patch('services.fe_receptor_service.check_hacienda_status', return_value=fake_ok):
            res = poller_service.poll_pending_hacienda_documents(company_id='504470991', db_path=self.tmp_db)

        self.assertEqual(res['mr_consultados'], 1)
        self.assertEqual(res['mr_aceptados'], 1)
        self.assertEqual(res['mr_rechazados'], 0)

        with database.get_db(self.tmp_db) as conn:
            row = conn.execute("SELECT estado_hacienda, hacienda_mensaje FROM received_documents WHERE id = ?", (rec['id'],)).fetchone()
        self.assertEqual(row['estado_hacienda'], 'aceptado')
        self.assertIn('poller MR', row['hacienda_mensaje'])

    def test_04_d150_reporte_incluye_credito_fiscal_y_iva_neto(self):
        from services import ventas_reportes_service as rep_service

        # 1. Emitir una venta gravada al 13% por 100,000 (IVA Débito = 13,000)
        doc = emission_service.emitir_comprobante('504470991', {
            'tipo_documento': '01',
            'customer_nombre': 'Cliente D150',
            'customer_email': 'd150@test.cr',
            'condicion_venta': '01',
            'medio_pago': '01',
            'lineas': [{
                'descripcion': 'Servicio Profesional',
                'cantidad': 1,
                'precio_unitario': 100000.0,
                'tarifa_iva_codigo': '08',
                'codigo_cabys': '8313100000000'
            }]
        }, actor='emisor_mr', db_path=self.tmp_db)
        self.assertAlmostEqual(doc['total_impuestos'], 13000.0, places=2)

        # 2. Insertar 2 Mensajes Receptor en received_documents:
        #    - Uno ACEPTADO (mensaje '1', estado 'aceptado') con IVA acreditable = 6,500
        #    - Uno RECHAZADO (mensaje '3', estado 'aceptado') con IVA = 3,000 -> NO debe sumar crédito
        today_iso = doc['fecha_emision'][:10] + 'T10:00:00-06:00'
        with database.get_db(self.tmp_db) as conn:
            conn.execute("""
                INSERT INTO received_documents (
                    id, company_id, clave_proveedor, emisor_nombre, emisor_identificacion,
                    fecha_emision_doc, monto_total_impuesto, total_factura, mensaje,
                    condicion_impuesto, monto_impuesto_acreditar, monto_gasto_aplicable,
                    tipo_mr, consecutivo_receptor, estado_hacienda, usuario_creacion
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                'mr_ok_1', '504470991', '50601122600310199988800100001010000000099112345671',
                'Proveedor A', '3101999888', today_iso, 6500.0, 56500.0, '1',
                '01', 6500.0, 50000.0, '05', '00100001050000000001', 'aceptado', 'admin'
            ))
            conn.execute("""
                INSERT INTO received_documents (
                    id, company_id, clave_proveedor, emisor_nombre, emisor_identificacion,
                    fecha_emision_doc, monto_total_impuesto, total_factura, mensaje,
                    condicion_impuesto, monto_impuesto_acreditar, monto_gasto_aplicable,
                    tipo_mr, consecutivo_receptor, estado_hacienda, usuario_creacion
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                'mr_rej_2', '504470991', '50601122600310199988800100001010000000099112345672',
                'Proveedor B', '3101999889', today_iso, 3000.0, 26000.0, '3',
                '05', 3000.0, 0.0, '07', '00100001070000000001', 'aceptado', 'admin'
            ))

        # 3. Consultar reporte D-150 con rango de fecha de hoy
        day_str = doc['fecha_emision'][:10]
        rep = rep_service.get_d104_iva_report('504470991', start_date=day_str, end_date=day_str, db_path=self.tmp_db)
        res = rep['resumen']
        self.assertAlmostEqual(res['iva_debito_neto_declarar'], 13000.0, places=2)
        self.assertAlmostEqual(res['credito_fiscal_iva'], 6500.0, places=2)
        self.assertAlmostEqual(res['gasto_aplicable_compras'], 50000.0, places=2)
        self.assertEqual(res['compras_aceptadas_count'], 1)
        self.assertAlmostEqual(res['iva_neto_pagar'], 6500.0, places=2)

        # 4. Verificar CSV contiene las nuevas filas de Crédito Fiscal y D-150
        csv_text = rep_service.export_report_to_csv('d104', rep)
        self.assertIn('REPORTE FISCAL D-150', csv_text)
        self.assertIn('IVA Credito Fiscal Compras MR (-)', csv_text)
        self.assertIn('IVA Neto a Pagar / Saldo a Favor (D-150)', csv_text)


if __name__ == '__main__':
    unittest.main()
