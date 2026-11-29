"""
FACTURAMI - Pruebas del acceso compartido a perfiles (invitaciones por codigo).

Escenario real: Marcos tiene su perfil en la cuenta de su contador anterior. Se transfiere la
propiedad a la cuenta de Marcos y se da acceso al contador nuevo; el contador anterior queda sin acceso.
"""
import json
import os
import tempfile
import unittest

TEST_TMP = tempfile.mkdtemp(prefix="facturami_test_access_")
TEST_DB = os.path.join(TEST_TMP, "test_access.db")
TEST_USERS = os.path.join(TEST_TMP, "test_users.json")
TEST_STORAGE = os.path.join(TEST_TMP, "storage")
TEST_USB_JSON = os.path.join(TEST_TMP, "usb_test.json")

os.environ['FACTURAMI_DB_PATH'] = TEST_DB
os.environ['FACTURAMI_USERS_FILE'] = TEST_USERS
os.environ['FACTURAMI_STORAGE_PATH'] = TEST_STORAGE
os.environ['FACTURAMI_USB_JSON'] = TEST_USB_JSON
os.environ['JWT_SECRET_KEY'] = 'test-secret-key-access-sharing-must-be-at-least-32-chars-long-123456'
os.environ['N8N_INTERNAL_SECRET'] = 'test-n8n-internal-secret-at-least-32-chars-long-abcdef123456789'
os.environ['N8N_WEBHOOK_URL'] = 'http://127.0.0.1:5678/webhook/test-importar'

import db as database
database.DB_PATH = TEST_DB
import services.auth_service as auth_service
auth_service.USERS_FILE = TEST_USERS
import services.sync_service as sync_service
sync_service.USB_JSON = TEST_USB_JSON

from app import create_app
from flask_jwt_extended import create_access_token

CID = 'cli_marcos'
ACCOUNTS = ('contador_anterior', 'marcos', 'contador_nuevo', 'intruso')


class TestAccesoCompartido(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        os.makedirs(TEST_STORAGE, exist_ok=True)
        database.init_db(TEST_DB)
        with database.get_db(TEST_DB) as conn:
            for u in ACCOUNTS:
                conn.execute(
                    "INSERT OR REPLACE INTO cuentas (username, nombre, email, role, activo) VALUES (?, ?, ?, 'contador', 1)",
                    (u, u.title(), f'{u}@test.cr'))
            conn.execute(
                "INSERT OR REPLACE INTO clientes (id, nombre, tipo, cuenta_id) VALUES (?, 'Marcos Perfil', 'PF', 'contador_anterior')",
                (CID,))
        with open(TEST_USERS, 'w', encoding='utf-8') as f:
            json.dump([{"username": u, "password_hash": "$2b$12$dummy", "role": "contador", "name": u, "active": True}
                       for u in ACCOUNTS], f)
        cls.app = create_app()
        cls.client = cls.app.test_client()
        with cls.app.app_context():
            cls.tok = {u: create_access_token(identity=u, additional_claims={'role': 'contador', 'name': u})
                       for u in ACCOUNTS}

    def h(self, user):
        return {'Authorization': f'Bearer {self.tok[user]}'}

    def invite(self, user, kind, company=CID):
        return self.client.post('/api/access/invites', json={'company_id': company, 'kind': kind}, headers=self.h(user))

    def redeem(self, user, code):
        return self.client.post('/api/access/redeem', json={'code': code}, headers=self.h(user))

    def pull(self, user):
        r = self.client.get('/api/sync/pull', headers=self.h(user))
        self.assertEqual(r.status_code, 200)
        return r.get_json()['data']

    def push_activos(self, user, value):
        payload = {'f_data_' + CID: {'activos': {'cor': {'x': value}, 'no_cor': {}, 'intan': {}, 'depre': {}}}}
        return self.client.post('/api/sync/push', json=payload, headers=self.h(user))

    def owner(self):
        with database.get_db(TEST_DB) as conn:
            return conn.execute("SELECT cuenta_id FROM clientes WHERE id = ?", (CID,)).fetchone()['cuenta_id']

    # ──────────────────────────────────────────────────────────────────────
    def test_flujo_completo_cambio_de_contador(self):
        # 1. Quien no es propietario no puede generar invitaciones
        self.assertEqual(self.invite('intruso', 'owner_transfer').status_code, 403)
        self.assertEqual(self.invite('marcos', 'owner_transfer').status_code, 403)
        self.assertEqual(self.invite('contador_anterior', 'otro_tipo').status_code, 400)

        # 2. El propietario actual genera el codigo de transferencia; Marcos lo canjea
        r = self.invite('contador_anterior', 'owner_transfer')
        self.assertEqual(r.status_code, 200)
        code = r.get_json()['data']['code']
        with database.get_db(TEST_DB) as conn:
            stored = [x['code_hash'] for x in conn.execute("SELECT code_hash FROM profile_invites").fetchall()]
        self.assertNotIn(code, stored)                      # nunca en texto plano
        self.assertNotIn(code.replace('-', ''), stored)

        self.assertEqual(self.redeem('contador_anterior', code).status_code, 400)   # no su propio perfil
        r = self.redeem('marcos', code.lower().replace('-', ' '))                    # tolera formato
        self.assertEqual(r.status_code, 200, r.get_json())
        self.assertEqual(self.owner(), 'marcos')
        self.assertEqual(self.redeem('marcos', code).status_code, 400)               # un solo uso

        # 3. El contador anterior pierde el acceso
        self.assertNotIn(CID, [c['id'] for c in self.pull('contador_anterior')['f_clients']])
        self.assertEqual(self.push_activos('contador_anterior', 5).status_code, 403)
        self.assertEqual(self.client.get('/api/access/company/' + CID, headers=self.h('contador_anterior')).status_code, 403)
        mine = [c for c in self.pull('marcos')['f_clients'] if c['id'] == CID][0]
        self.assertFalse(mine['shared'])

        # 4. Marcos (propietario) da acceso al contador nuevo
        code2 = self.invite('marcos', 'accountant_access').get_json()['data']['code']
        self.assertEqual(self.redeem('contador_nuevo', code2).status_code, 200)
        shared = [c for c in self.pull('contador_nuevo')['f_clients'] if c['id'] == CID][0]
        self.assertTrue(shared['shared'])
        self.assertEqual(shared['access_role'], 'contador')

        # 5. El contador nuevo NO puede invitar, listar ni revocar
        self.assertEqual(self.invite('contador_nuevo', 'accountant_access').status_code, 403)
        self.assertEqual(self.client.get('/api/access/company/' + CID, headers=self.h('contador_nuevo')).status_code, 403)
        self.assertEqual(self.client.delete(f'/api/access/company/{CID}/members/marcos', headers=self.h('contador_nuevo')).status_code, 403)

        # 6. El contador escribe contabilidad; el dispositivo de Marcos no la pisa
        self.assertEqual(self.push_activos('contador_nuevo', 1).status_code, 200)
        self.assertEqual(self.push_activos('marcos', 99).status_code, 200)            # ignorado en silencio
        self.assertEqual(self.pull('marcos')['f_data_' + CID]['activos']['cor']['x'], 1)

        # 7. El contador no puede modificar el perfil del propietario via f_clients
        r = self.client.post('/api/sync/push', headers=self.h('contador_nuevo'),
                             json={'f_clients': [{'id': CID, 'name': 'HACKEADO', 'type': 'PF'}]})
        self.assertEqual(r.status_code, 200)
        with database.get_db(TEST_DB) as conn:
            self.assertEqual(conn.execute("SELECT nombre FROM clientes WHERE id = ?", (CID,)).fetchone()['nombre'], 'Marcos Perfil')

        # 8. Marcos ve quien tiene acceso y lo revoca
        data = self.client.get('/api/access/company/' + CID, headers=self.h('marcos')).get_json()['data']
        self.assertEqual(data['owner'], 'marcos')
        self.assertEqual([m['username'] for m in data['members']], ['contador_nuevo'])
        self.assertEqual(self.client.delete(f'/api/access/company/{CID}/members/contador_nuevo', headers=self.h('marcos')).status_code, 200)
        self.assertNotIn(CID, [c['id'] for c in self.pull('contador_nuevo')['f_clients']])
        self.assertEqual(self.push_activos('contador_nuevo', 7).status_code, 403)
        # Marcos recupera el control de su contabilidad al no haber contador activo
        self.assertEqual(self.push_activos('marcos', 42).status_code, 200)
        self.assertEqual(self.pull('marcos')['f_data_' + CID]['activos']['cor']['x'], 42)

        # 9. Todo quedo auditado
        with database.get_db(TEST_DB) as conn:
            acciones = {r['accion'] for r in conn.execute("SELECT accion FROM audit_log").fetchall()}
        for esperado in ('perfil_invitacion_creada', 'perfil_propietario_transferido',
                         'perfil_acceso_contador_otorgado', 'perfil_acceso_revocado'):
            self.assertIn(esperado, acciones)

    def test_transferencia_revoca_contadores_del_propietario_anterior(self):
        with database.get_db(TEST_DB) as conn:
            conn.execute("INSERT OR REPLACE INTO clientes (id, nombre, tipo, cuenta_id) VALUES ('cli_x', 'X', 'PF', 'contador_anterior')")
        code = self.invite('contador_anterior', 'accountant_access', 'cli_x').get_json()['data']['code']
        self.assertEqual(self.redeem('contador_nuevo', code).status_code, 200)
        code = self.invite('contador_anterior', 'owner_transfer', 'cli_x').get_json()['data']['code']
        self.assertEqual(self.redeem('marcos', code).status_code, 200)
        self.assertNotIn('cli_x', [c['id'] for c in self.pull('contador_nuevo')['f_clients']])

    def test_codigo_vencido_y_fuerza_bruta(self):
        with database.get_db(TEST_DB) as conn:
            conn.execute("INSERT OR REPLACE INTO clientes (id, nombre, tipo, cuenta_id) VALUES ('cli_y', 'Y', 'PF', 'contador_anterior')")
        code = self.invite('contador_anterior', 'accountant_access', 'cli_y').get_json()['data']['code']
        with database.get_db(TEST_DB) as conn:
            conn.execute("UPDATE profile_invites SET expires_at = '2000-01-01T00:00:00Z' WHERE company_id = 'cli_y'")
        self.assertEqual(self.redeem('contador_nuevo', code).status_code, 400)

        code = self.invite('contador_anterior', 'accountant_access', 'cli_y').get_json()['data']['code']
        for _ in range(5):
            self.assertEqual(self.redeem('intruso', 'AAAA-BBBB-CCCC').status_code, 400)
        self.assertEqual(self.redeem('intruso', code).status_code, 429)             # bloqueado aunque acierte
        self.assertEqual(self.redeem('contador_nuevo', code).status_code, 200)       # otra cuenta no se afecta

    def test_requiere_autenticacion(self):
        self.assertEqual(self.client.post('/api/access/redeem', json={'code': 'x'}).status_code, 401)
        self.assertEqual(self.client.post('/api/access/invites', json={}).status_code, 401)


if __name__ == '__main__':
    unittest.main()
