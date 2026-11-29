"""
FACTURAMI - Acceso compartido a perfiles de empresa (invitaciones por codigo).
==============================================================================
Permite cambiar de contador SIN compartir usuarios ni contrasenas:

  1. Transferencia de propietario  (kind='owner_transfer')
     El propietario actual (p. ej. la cuenta del contador anterior) genera un codigo.
     Quien lo canjea (el cliente, con su propia cuenta) pasa a ser el PROPIETARIO del perfil.
     El propietario anterior pierde todo acceso, y tambien cualquier contador que
     el propietario anterior hubiera autorizado.

  2. Acceso de contador  (kind='accountant_access')
     El propietario genera un codigo; el contador nuevo lo canjea con su cuenta y la empresa
     aparece en su lista de clientes con rol 'contador'. El propietario puede revocarlo
     en cualquier momento.

Seguridad:
  - El codigo se guarda solo como hash SHA-256; se muestra una unica vez.
  - Vence a las 48 h y es de un solo uso.
  - Solo el propietario genera, lista o revoca. Un contador invitado NO puede invitar ni revocar.
  - Freno de fuerza bruta: 5 canjes fallidos en 15 min bloquean la cuenta temporalmente.
  - Las credenciales de Hacienda, el PIN y el certificado .p12 NO viajan en la invitacion: siguen
    cifrados por empresa y el rol 'contador' no tiene el permiso config.secrets.
  - Todo queda en audit_log (inmutable).
"""
import hashlib
import secrets
import uuid
from datetime import datetime, timedelta, timezone

import db as database
from services.authz import valid_client_id

KIND_TRANSFER = 'owner_transfer'
KIND_ACCOUNTANT = 'accountant_access'
KINDS = (KIND_TRANSFER, KIND_ACCOUNTANT)

INVITE_TTL_HOURS = 48
MAX_FAILED_ATTEMPTS = 5
ATTEMPT_WINDOW_MINUTES = 15

# Alfabeto sin caracteres ambiguos (0/O, 1/I/L)
_ALPHABET = 'ABCDEFGHJKMNPQRSTUVWXYZ23456789'
_ISO = '%Y-%m-%dT%H:%M:%SZ'


class AccessError(Exception):
    """Error de negocio con codigo HTTP asociado."""

    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def _now():
    return datetime.now(timezone.utc)


def _iso(dt):
    return dt.strftime(_ISO)


def _parse(ts):
    return datetime.strptime(ts, _ISO).replace(tzinfo=timezone.utc)


def normalize_code(code):
    return ''.join(ch for ch in str(code or '').upper() if ch.isalnum())


def _hash_code(code):
    return hashlib.sha256(normalize_code(code).encode('utf-8')).hexdigest()


def _new_code():
    raw = ''.join(secrets.choice(_ALPHABET) for _ in range(12))
    return f"{raw[0:4]}-{raw[4:8]}-{raw[8:12]}"


def _user(username):
    return str(username or '').strip().lower()


def _owner_of(conn, company_id):
    row = conn.execute("SELECT cuenta_id, nombre FROM clientes WHERE id = ?", (company_id,)).fetchone()
    if not row:
        return None, None
    return _user(row['cuenta_id']), row['nombre']


def _require_owner(conn, actor, company_id):
    """Solo el propietario actual. Respuesta 403 generica para no revelar si la empresa existe."""
    if not valid_client_id(company_id):
        raise AccessError('Empresa invalida', 400)
    owner, name = _owner_of(conn, company_id)
    if owner is None or owner != _user(actor):
        raise AccessError('Solo el propietario del perfil puede realizar esta accion', 403)
    return name


def _active_account(conn, username):
    row = conn.execute(
        "SELECT username, nombre, activo, max_clientes FROM cuentas WHERE LOWER(TRIM(username)) = ?",
        (_user(username),)
    ).fetchone()
    if row is None or (row['activo'] is not None and int(row['activo']) == 0):
        return None
    return row


# ─────────────────────────────────────────────────────────────────────────────
#  Crear invitacion
# ─────────────────────────────────────────────────────────────────────────────

def create_invite(actor, company_id, kind):
    if kind not in KINDS:
        raise AccessError('Tipo de invitacion invalido', 400)
    actor = _user(actor)
    now = _now()
    code = _new_code()
    expires = now + timedelta(hours=INVITE_TTL_HOURS)

    with database.get_db() as conn:
        company_name = _require_owner(conn, actor, company_id)
        # Una sola invitacion vigente por empresa y tipo
        conn.execute(
            "UPDATE profile_invites SET status = 'revoked' "
            "WHERE company_id = ? AND kind = ? AND status = 'pending'",
            (company_id, kind)
        )
        conn.execute(
            "INSERT INTO profile_invites (id, company_id, kind, code_hash, created_by, status, expires_at, created_at) "
            "VALUES (?, ?, ?, ?, ?, 'pending', ?, ?)",
            (str(uuid.uuid4()), company_id, kind, _hash_code(code), actor, _iso(expires), _iso(now))
        )
        database.insert_audit_log(conn, 'perfil_invitacion_creada', actor, 'cliente', company_id,
                                  {'tipo': kind, 'vence': _iso(expires)})
    return {'code': code, 'kind': kind, 'company_id': company_id,
            'company_name': company_name, 'expires_at': _iso(expires)}


# ─────────────────────────────────────────────────────────────────────────────
#  Canjear invitacion
# ─────────────────────────────────────────────────────────────────────────────

def _failed_attempts(conn, actor):
    since = _iso(_now() - timedelta(minutes=ATTEMPT_WINDOW_MINUTES))
    return conn.execute(
        "SELECT COUNT(*) FROM profile_invite_attempts WHERE username = ? AND created_at >= ?",
        (actor, since)
    ).fetchone()[0]


def _register_failed_attempt(actor):
    # Bloque propio: debe confirmarse aunque despues se lance la excepcion.
    with database.get_db() as conn:
        conn.execute("INSERT INTO profile_invite_attempts (username, created_at) VALUES (?, ?)",
                     (actor, _iso(_now())))


def redeem_invite(actor, code):
    actor = _user(actor)
    code_norm = normalize_code(code)
    if len(code_norm) != 12:
        _register_failed_attempt(actor)
        raise AccessError('Codigo invalido o vencido', 400)

    with database.get_db() as conn:
        if _failed_attempts(conn, actor) >= MAX_FAILED_ATTEMPTS:
            raise AccessError('Demasiados intentos fallidos. Intenta de nuevo en unos minutos', 429)
        inv = conn.execute(
            "SELECT * FROM profile_invites WHERE code_hash = ? AND status = 'pending'",
            (_hash_code(code_norm),)
        ).fetchone()
    if inv is None or _parse(inv['expires_at']) < _now():
        _register_failed_attempt(actor)
        raise AccessError('Codigo invalido o vencido', 400)

    company_id = inv['company_id']
    with database.get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        # Revalidar dentro de la transaccion (otro canje concurrente o cambio de propietario)
        inv = conn.execute("SELECT * FROM profile_invites WHERE id = ? AND status = 'pending'",
                           (inv['id'],)).fetchone()
        if inv is None:
            raise AccessError('Codigo invalido o vencido', 400)
        owner, company_name = _owner_of(conn, company_id)
        if owner is None or owner != _user(inv['created_by']):
            conn.execute("UPDATE profile_invites SET status = 'revoked' WHERE id = ?", (inv['id'],))
            raise AccessError('La invitacion ya no es valida porque cambio el propietario del perfil', 409)
        if owner == actor:
            raise AccessError('No puedes canjear una invitacion de tu propio perfil', 400)

        account = _active_account(conn, actor)
        if account is None:
            raise AccessError('Tu cuenta no esta activa', 403)

        if inv['kind'] == KIND_TRANSFER:
            _apply_owner_transfer(conn, inv, owner, account, company_id, company_name)
        else:
            _apply_accountant_access(conn, inv, owner, account, company_id)

        now = _iso(_now())
        conn.execute("UPDATE profile_invites SET status = 'used', used_by = ?, used_at = ? WHERE id = ?",
                     (actor, now, inv['id']))
    return {'kind': inv['kind'], 'company_id': company_id, 'company_name': company_name}


def _apply_owner_transfer(conn, inv, old_owner, account, company_id, company_name):
    new_owner = _user(account['username'])
    owned = conn.execute(
        "SELECT COUNT(*) FROM clientes WHERE LOWER(TRIM(cuenta_id)) = ?", (new_owner,)
    ).fetchone()[0]
    limit = account['max_clientes']
    if limit is not None and int(limit) < 9999 and owned >= int(limit):
        raise AccessError('Tu plan alcanzo el limite de clientes; contacta al administrador', 409)

    conn.execute("UPDATE clientes SET cuenta_id = ?, updated_at = datetime('now','localtime') WHERE id = ?",
                 (account['username'], company_id))
    # El nuevo propietario ya no es "miembro"; se revocan los contadores del propietario anterior.
    conn.execute("UPDATE company_users SET activo = 0 WHERE company_id = ? AND LOWER(username) = ?",
                 (company_id, new_owner))
    conn.execute("UPDATE company_users SET activo = 0 WHERE company_id = ? AND role = 'contador'",
                 (company_id,))
    # Cualquier otra invitacion pendiente creada por el propietario anterior deja de valer
    conn.execute("UPDATE profile_invites SET status = 'revoked' WHERE company_id = ? AND status = 'pending' AND id != ?",
                 (company_id, inv['id']))
    database.insert_audit_log(conn, 'perfil_propietario_transferido', new_owner, 'cliente', company_id,
                              {'empresa': company_name, 'propietario_anterior': old_owner,
                               'propietario_nuevo': new_owner, 'invitacion': inv['id']})


def _apply_accountant_access(conn, inv, owner, account, company_id):
    username = _user(account['username'])
    conn.execute("""
        INSERT INTO company_users (id, company_id, username, role, activo, created_by)
        VALUES (?, ?, ?, 'contador', 1, ?)
        ON CONFLICT(company_id, username) DO UPDATE SET role = 'contador', activo = 1
    """, (str(uuid.uuid4()), company_id, username, owner))
    database.insert_audit_log(conn, 'perfil_acceso_contador_otorgado', username, 'cliente', company_id,
                              {'propietario': owner, 'contador': username, 'invitacion': inv['id']})


# ─────────────────────────────────────────────────────────────────────────────
#  Consultar y revocar (solo propietario)
# ─────────────────────────────────────────────────────────────────────────────

def list_access(actor, company_id):
    with database.get_db() as conn:
        _require_owner(conn, actor, company_id)
        owner, _name = _owner_of(conn, company_id)
        members = conn.execute(
            "SELECT u.username, u.role, u.activo, u.created_at, c.nombre AS nombre "
            "FROM company_users u LEFT JOIN cuentas c ON LOWER(TRIM(c.username)) = LOWER(TRIM(u.username)) "
            "WHERE u.company_id = ? AND u.activo = 1 ORDER BY u.role, u.username",
            (company_id,)
        ).fetchall()
        pending = conn.execute(
            "SELECT id, kind, expires_at, created_at FROM profile_invites "
            "WHERE company_id = ? AND status = 'pending' ORDER BY created_at DESC",
            (company_id,)
        ).fetchall()
    now = _now()
    return {
        'owner': owner,
        'members': [dict(m) for m in members],
        'pending_invites': [dict(p) for p in pending if _parse(p['expires_at']) >= now],
    }


def revoke_member(actor, company_id, username):
    target = _user(username)
    with database.get_db() as conn:
        _require_owner(conn, actor, company_id)
        cur = conn.execute(
            "UPDATE company_users SET activo = 0 WHERE company_id = ? AND LOWER(username) = ? AND activo = 1",
            (company_id, target)
        )
        if cur.rowcount == 0:
            raise AccessError('Ese usuario no tiene acceso activo a la empresa', 404)
        database.insert_audit_log(conn, 'perfil_acceso_revocado', _user(actor), 'cliente', company_id,
                                  {'usuario_revocado': target})


def revoke_invite(actor, company_id, invite_id):
    with database.get_db() as conn:
        _require_owner(conn, actor, company_id)
        cur = conn.execute(
            "UPDATE profile_invites SET status = 'revoked' WHERE id = ? AND company_id = ? AND status = 'pending'",
            (invite_id, company_id)
        )
        if cur.rowcount == 0:
            raise AccessError('Invitacion no encontrada o ya utilizada', 404)
        database.insert_audit_log(conn, 'perfil_invitacion_revocada', _user(actor), 'cliente', company_id,
                                  {'invitacion': invite_id})
