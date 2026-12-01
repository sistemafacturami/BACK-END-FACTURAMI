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


if __name__ == '__main__':
    unittest.main()
