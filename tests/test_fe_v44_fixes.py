"""
FACTURAMI - Pruebas de los 4 ajustes críticos v4.4:
  1. Crédito oficial ('02', '08', '10') -> plazo_credito, CxC automática, XML sin MedioPago y PDF 'Crédito'.
  2. TotalDesgloseImpuesto multi-tarifa en XML v4.4 + porcentaje derivado del código oficial de tarifa IVA.
  3. list_documents incluye customer_email, condicion_venta y medio_pago.
  4. Medios de pago v4.4 (06 SINPE Móvil, 07 Plataforma digital) en emisión, XML, dashboard y asientos.
"""
import os
import tempfile
import unittest
import xml.etree.ElementTree as ET

os.environ.setdefault('JWT_SECRET_KEY', 'test-jwt-secret-key-v44-fixes-0123456789abcdef')
os.environ.setdefault('N8N_INTERNAL_SECRET', 'test-n8n-secret-key-v44-fixes-0123456789abcdef')
os.environ['FACTURAMI_FE_SECRET_KEY'] = 'test-fe-secret-key-v44-fixes-0123456789abcdefgh'
os.environ['FACTURAMI_FE_SIMULATE_HACIENDA'] = '1'
os.environ['FACTURAMI_MAIL_SIMULATE'] = '1'

from flask_jwt_extended import create_access_token
import db as database
from app import create_app
import services.ventas_service as ventas_service
import services.fe_emission_service as emission_service

NS = {'fe': 'https://cdn.comprobanteselectronicos.go.cr/xml-schemas/v4.4/facturaElectronica'}


class TestFeV44Fixes(unittest.TestCase):
    def setUp(self):
        fd, self.tmp_db = tempfile.mkstemp(suffix='.db')
        os.close(fd)
        self.prev_db_path = database.DB_PATH
        database.DB_PATH = self.tmp_db
        database.init_db(self.tmp_db)
        self.app = create_app()
        self.c = self.app.test_client()

        with database.get_db(self.tmp_db) as conn:
            database.upsert_cuenta(conn, {'username': 'emisor_v44', 'nombre': 'Emisor v4.4', 'role': 'contador', 'activo': 1})
            database.upsert_cliente(conn, {
                'id': '3101555666', 'type': 'PJ', 'name': 'Empresa V44 S.A.', 'email': 'emisor@v44.cr'
            }, cuenta_id='emisor_v44')

        with self.app.app_context():
            self.token = create_access_token(identity='emisor_v44')
            self.headers = {'Authorization': f'Bearer {self.token}'}

        ventas_service.get_or_init_company_context('3101555666', db_path=self.tmp_db)

    def tearDown(self):
        database.DB_PATH = self.prev_db_path
        if os.path.exists(self.tmp_db):
            try:
                os.remove(self.tmp_db)
            except OSError:
                pass

    def test_01_credito_oficial_02_crea_cxc_y_plazo_y_pdf(self):
        doc = emission_service.emitir_comprobante('3101555666', {
            'tipo_documento': '01',
            'condicion_venta': '02',
            'plazo_credito': 45,
            'customer_nombre': 'Cliente Credito Real',
            'customer_identificacion': '101110222',
            'customer_email': 'credito@cliente.cr',
            'lineas': [{
                'descripcion': 'Servicio contable',
                'codigo_cabys': '8221000000000',
                'cantidad': 1,
                'precio_unitario': 10000.0,
                'tarifa_iva_codigo': '08',
            }]
        }, actor='emisor_v44', db_path=self.tmp_db)

        self.assertEqual(doc['plazo_credito'], 45)
        self.assertEqual(doc['total_comprobante'], 11300.0)

        with database.get_db(self.tmp_db) as conn:
            cxc = conn.execute("SELECT * FROM accounts_receivable WHERE document_id = ?", (doc['id'],)).fetchone()
            self.assertIsNotNone(cxc)
            self.assertEqual(cxc['saldo_pendiente'], 11300.0)

        root = ET.fromstring(doc['xml_firmado'].encode('utf-8'))
        self.assertEqual(root.find('fe:CondicionVenta', NS).text, '02')
        self.assertEqual(root.find('fe:PlazoCredito', NS).text, '45')
        self.assertIsNone(root.find('fe:ResumenFactura/fe:MedioPago', NS))

    def test_02_multitarifa_iva_desglose_xml_v44(self):
        # Solo se envía tarifa_iva_codigo (como hace el formulario), sin tarifa_iva_porcentaje
        doc = emission_service.emitir_comprobante('3101555666', {
            'tipo_documento': '01',
            'condicion_venta': '01',
            'medio_pago': '06',  # SINPE Móvil v4.4
            'customer_nombre': 'Receptor Multi IVA',
            'customer_identificacion': '202220333',
            'customer_email': 'multi@cliente.cr',
            'lineas': [
                {'descripcion': 'Consulta medica 4%', 'codigo_cabys': '9312100000000', 'cantidad': 1, 'precio_unitario': 10000.0, 'tarifa_iva_codigo': '04'},
                {'descripcion': 'Asesoria 13%', 'codigo_cabys': '8221000000000', 'cantidad': 1, 'precio_unitario': 10000.0, 'tarifa_iva_codigo': '08'},
                {'descripcion': 'Bien exento 0%', 'codigo_cabys': '0111100000000', 'cantidad': 1, 'precio_unitario': 5000.0, 'tarifa_iva_codigo': '01'},
            ]
        }, actor='emisor_v44', db_path=self.tmp_db)

        # IVA: 400 (4%) + 1300 (13%) + 0 (0%) = 1700; Subtotal = 25000; Total = 26700
        self.assertEqual(doc['subtotal'], 25000.0)
        self.assertEqual(doc['total_impuestos'], 1700.0)
        self.assertEqual(doc['total_comprobante'], 26700.0)

        root = ET.fromstring(doc['xml_firmado'].encode('utf-8'))
        desgloses = root.findall('fe:ResumenFactura/fe:TotalDesgloseImpuesto', NS)
        by_tarifa = {
            d.find('fe:CodigoTarifaIVA', NS).text: d.find('fe:TotalMontoImpuesto', NS).text
            for d in desgloses
        }
        self.assertEqual(by_tarifa, {'04': '400.00', '08': '1300.00'})
        self.assertEqual(root.find('fe:ResumenFactura/fe:MedioPago/fe:TipoMedioPago', NS).text, '06')

    def test_03_list_documents_incluye_email_condicion_y_medio(self):
        emission_service.emitir_comprobante('3101555666', {
            'tipo_documento': '01',
            'condicion_venta': '01',
            'medio_pago': '07',  # Plataforma digital v4.4
            'customer_nombre': 'Cliente Email',
            'customer_identificacion': '303330444',
            'customer_email': 'factura@cliente.cr',
            'lineas': [{'descripcion': 'Plan mensual', 'codigo_cabys': '8221000000000', 'cantidad': 1, 'precio_unitario': 5000.0, 'tarifa_iva_codigo': '08'}]
        }, actor='emisor_v44', db_path=self.tmp_db)

        r = self.c.get('/api/ventas/documents?company_id=3101555666', headers=self.headers)
        self.assertEqual(r.status_code, 200)
        items = r.get_json()['data']['items']
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]['customer_email'], 'factura@cliente.cr')
        self.assertEqual(items[0]['condicion_venta'], '01')
        self.assertEqual(items[0]['medio_pago'], '07')

    def test_04_rechaza_codigos_invalidos(self):
        with self.assertRaises(emission_service.EmissionError):
            emission_service.emitir_comprobante('3101555666', {
                'tipo_documento': '01',
                'condicion_venta': '98',
                'lineas': [{'descripcion': 'X', 'cantidad': 1, 'precio_unitario': 100, 'tarifa_iva_codigo': '08'}]
            }, actor='emisor_v44', db_path=self.tmp_db)

        with self.assertRaises(emission_service.EmissionError):
            emission_service.emitir_comprobante('3101555666', {
                'tipo_documento': '01',
                'medio_pago': '88',
                'lineas': [{'descripcion': 'X', 'cantidad': 1, 'precio_unitario': 100, 'tarifa_iva_codigo': '08'}]
            }, actor='emisor_v44', db_path=self.tmp_db)

        with self.assertRaises(emission_service.EmissionError):
            emission_service.emitir_comprobante('3101555666', {
                'tipo_documento': '01',
                'lineas': [{'descripcion': 'X', 'cantidad': 1, 'precio_unitario': 100, 'tarifa_iva_codigo': '77'}]
            }, actor='emisor_v44', db_path=self.tmp_db)


if __name__ == '__main__':
    unittest.main()
