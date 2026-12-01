"""
FACTURAMI - Pruebas de los 3 bloques de operación y estabilidad:
  1. Correo automático post-aceptación (con los 3 archivos oficiales: PDF + XML + MensajeHacienda)
     y bloqueo de poller único.
  2. Respaldo seguro en caliente de SQLite (WAL-safe, integrity_check, gzip y rotación).
  3. Recuperación de contraseña por correo (/api/auth/forgot-password y /api/auth/reset-password).
"""
import gzip
import os
import shutil
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault('JWT_SECRET_KEY', 'test-jwt-secret-ops-hardening-0123456789abcdef')
os.environ.setdefault('N8N_INTERNAL_SECRET', 'test-n8n-secret-ops-hardening-0123456789abcdef')
os.environ['FACTURAMI_FE_SECRET_KEY'] = 'test-fe-secret-ops-hardening-0123456789abcdefgh'
os.environ['FACTURAMI_FE_SIMULATE_HACIENDA'] = '1'
os.environ['FACTURAMI_MAIL_SIMULATE'] = '1'
os.environ['FACTURAMI_ENABLE_POLLER'] = '0'

import bcrypt
import db as database
from app import create_app
import services.ventas_service as ventas_service
import services.ventas_config_service as cfg_service
import services.fe_emission_service as emission_service
import services.fe_poller_service as poller_service
import services.fe_mail_service as mail_service
import services.auth_service as auth_service
from scripts.backup_db import create_sqlite_backup


class TestOpsHardening(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp(prefix='facturami_ops_')
        self.tmp_db = os.path.join(self.tmp_dir, 'ops.db')
        self.prev_db_path = database.DB_PATH
        database.DB_PATH = self.tmp_db
        database.init_db(self.tmp_db)
        ventas_service.init_ventas_schema(self.tmp_db)
        self.app = create_app()
        self.c = self.app.test_client()

        pw_hash = bcrypt.hashpw(b'ClaveInicial123!', bcrypt.gensalt()).decode('utf-8')
        with database.get_db(self.tmp_db) as conn:
            conn.execute(
                "INSERT OR REPLACE INTO cuentas (username, nombre, email, password_hash, role, activo) "
                "VALUES ('marcos_ops', 'Marcos Ops', 'marcos.ops@test.cr', ?, 'contador', 1)",
                (pw_hash,)
            )
            database.upsert_cliente(conn, {
                'id': '3101666777', 'type': 'PJ', 'name': 'Ops Empresa S.A.', 'email': 'emisor@ops.cr'
            }, cuenta_id='marcos_ops')
        ventas_service.get_or_init_company_context('3101666777', db_path=self.tmp_db)

    def tearDown(self):
        poller_service.stop_hacienda_poller()
        database.DB_PATH = self.prev_db_path
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_01_correo_post_aceptacion_adjunta_xml_hacienda(self):
        cfg_service.update_smtp_settings('3101666777', {
            'smtp_host': 'smtp.gmail.com', 'smtp_port': 587,
            'smtp_user': 'sistema@ops.cr', 'smtp_password': 'app-password-16ch',
            'smtp_enabled': 1
        }, actor='marcos_ops')

        # Guardar credenciales dummy de Hacienda para que emitir pase a estado 'enviado' (simulado)
        cfg_service.update_hacienda_credentials('3101666777', {
            'ambiente': 'stag', 'username': 'u@stag', 'password': 'p'
        }, actor='marcos_ops')

        doc = emission_service.emitir_comprobante('3101666777', {
            'tipo_documento': '01',
            'customer_nombre': 'Cliente Final',
            'customer_email': 'cliente@ops.cr',
            'lineas': [{'descripcion': 'Servicio', 'codigo_cabys': '8221000000000', 'cantidad': 1, 'precio_unitario': 5000, 'tarifa_iva_codigo': '08'}]
        }, actor='marcos_ops', db_path=self.tmp_db)

        # Al emitir quedó en 'enviado' -> correo queda 'pendiente_aceptacion' sin bloquear
        self.assertEqual(doc['estado_comprobante'], 'enviado')
        self.assertEqual(doc['correo_estado'], 'pendiente_aceptacion')

        # Al ejecutar el poller -> pasa a 'aceptado' con MensajeHacienda y despacha correo automáticamente
        res = poller_service.poll_pending_hacienda_documents(company_id='3101666777', db_path=self.tmp_db)
        self.assertEqual(res['aceptados'], 1)

        doc_after = emission_service.get_document('3101666777', doc['id'], db_path=self.tmp_db)
        self.assertEqual(doc_after['estado_comprobante'], 'aceptado')
        self.assertIn('<MensajeHacienda', doc_after['xml_respuesta_hacienda'])
        self.assertEqual(doc_after['correo_estado'], 'enviado')

        # Reenvío manual sobre documento ya aceptado incluye los 3 adjuntos (PDF, XML firmado, XML respuesta)
        mail_res = mail_service.send_document_email('3101666777', doc['id'], db_path=self.tmp_db)
        self.assertEqual(len(mail_res['adjuntos']), 3)
        self.assertTrue(any(a.endswith('_respuesta.xml') for a in mail_res['adjuntos']))

    def test_02_backup_sqlite_wal_integrity_y_rotacion(self):
        bdir = os.path.join(self.tmp_dir, 'backups')
        r1 = create_sqlite_backup(self.tmp_db, bdir, keep=2)
        self.assertTrue(r1['ok'])
        self.assertTrue(os.path.exists(r1['file']))
        self.assertGreater(r1['size_bytes'], 0)

        # Descomprimir y verificar que SQLite abre el backup íntegro con los datos
        restored = os.path.join(self.tmp_dir, 'restored.db')
        with gzip.open(r1['file'], 'rb') as fi, open(restored, 'wb') as fo:
            shutil.copyfileobj(fi, fo)
        conn = sqlite3.connect(restored)
        try:
            self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone()[0], 'ok')
            cnt = conn.execute("SELECT COUNT(*) FROM cuentas WHERE username = 'marcos_ops'").fetchone()[0]
            self.assertEqual(cnt, 1)
        finally:
            conn.close()

        # Probar rotación (crear archivos más viejos ficticios y validar keep=2)
        for old_name in ('facturami_20250101_000001.db.gz', 'facturami_20250102_000001.db.gz'):
            open(os.path.join(bdir, old_name), 'wb').write(b'old')
        r2 = create_sqlite_backup(self.tmp_db, bdir, keep=2)
        remaining = [f for f in os.listdir(bdir) if f.endswith('.db.gz')]
        self.assertLessEqual(len(remaining), 2)
        self.assertTrue(len(r2['deleted_old']) >= 1)

    def test_03_recuperacion_contrasena_flujo_completo(self):
        captured = {}

        def fake_send(to_email, subject, text_body, html_body='', db_path=None):
            captured['to'] = to_email
            captured['text'] = text_body
            # Extraer código de 6 dígitos
            import re
            m = re.search(r'\b(\d{6})\b', text_body)
            captured['code'] = m.group(1) if m else ''
            return {'ok': True, 'destinatario': to_email, 'simulado': True}

        with patch('services.fe_mail_service.send_transactional_email', side_effect=fake_send):
            # 1. Solicitar código por correo
            r1 = self.c.post('/api/auth/forgot-password', json={'identifier': 'marcos.ops@test.cr'})
            self.assertEqual(r1.status_code, 200)
            self.assertEqual(captured.get('to'), 'marcos.ops@test.cr')
            self.assertEqual(len(captured.get('code', '')), 6)

            # 2. Usuario inexistente devuelve el mismo 200 genérico (sin enumeración)
            r_ghost = self.c.post('/api/auth/forgot-password', json={'identifier': 'no_existe_xyz'})
            self.assertEqual(r_ghost.status_code, 200)

        # 3. Código incorrecto rechazado
        r_bad = self.c.post('/api/auth/reset-password', json={
            'identifier': 'marcos_ops', 'code': '000000', 'new_password': 'NuevaClaveSegura99!'
        })
        self.assertEqual(r_bad.status_code, 400)

        # 4. Código correcto actualiza contraseña
        r_ok = self.c.post('/api/auth/reset-password', json={
            'identifier': 'marcos_ops', 'code': captured['code'], 'new_password': 'NuevaClaveSegura99!'
        })
        self.assertEqual(r_ok.status_code, 200)

        # 5. El mismo código no se puede reutilizar
        r_reuse = self.c.post('/api/auth/reset-password', json={
            'identifier': 'marcos_ops', 'code': captured['code'], 'new_password': 'OtraClaveSegura88!'
        })
        self.assertEqual(r_reuse.status_code, 400)

        # 6. Verificar login con la contraseña nueva y rechazo de la anterior
        self.assertIsNone(auth_service.authenticate('marcos_ops', 'ClaveInicial123!'))
        u = auth_service.authenticate('marcos_ops', 'NuevaClaveSegura99!')
        self.assertIsNotNone(u)
        self.assertEqual(u['username'], 'marcos_ops')


if __name__ == '__main__':
    unittest.main()
