"""
FACTURAMI - Servicio de Autenticacion.
Logica de negocio para login, verificacion de usuarios y tokens.
"""
import hashlib
import json
import os
import secrets
import uuid
from datetime import datetime, timedelta, timezone
import bcrypt

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
USERS_FILE = os.environ.get('FACTURAMI_USERS_FILE') or os.path.join(BASE_DIR, 'users.json')


def _load_users():
    """Carga usuarios desde users.json."""
    from services.users_store import load_users as _store_load
    return _store_load(USERS_FILE)


def authenticate(username, password):
    """
    Valida credenciales del usuario de forma flexible y segura:
    - Insensible a mayusculas/minusculas (e.g. FYM == fym == Fym)
    - Soporta inicio de sesion por usuario o por correo electronico
    - Valida contra users.json Y contra la base de datos SQLite (tabla cuentas)
    """
    if not username or not password:
        return None

    u_clean = username.strip().lower()
    p_clean = password.strip()

    # 1. Buscar en users.json
    users = _load_users()
    user = next((
        u for u in users 
        if (u.get('username') or '').strip().lower() == u_clean 
        or (u.get('email') and u.get('email').strip().lower() == u_clean)
        or (u.get('nombre') and u.get('nombre').strip().lower() == u_clean)
    ), None)

    # 2. Buscar en SQLite cuentas
    cuenta_db = None
    try:
        import db as database
        with database.get_db() as conn:
            cur = conn.execute(
                "SELECT * FROM cuentas WHERE LOWER(TRIM(username)) = ? OR (email != '' AND LOWER(TRIM(email)) = ?) OR (nombre != '' AND LOWER(TRIM(nombre)) = ?)",
                (u_clean, u_clean, u_clean)
            )
            row = cur.fetchone()
            if row:
                cuenta_db = dict(row)
    except Exception as e:
        print(f"[AUTH] Error consultando SQLite cuentas: {e}")

    # Obtener el hash de contraseña (prioridad a base de datos SQLite)
    pw_hash = (cuenta_db or {}).get('password_hash') or (user or {}).get('password_hash')

    if not pw_hash:
        print(f"[AUTH] Usuario '{username}' no encontrado ni en users.json ni en cuentas SQLite.")
        return None

    # Validar password con bcrypt
    try:
        if not bcrypt.checkpw(p_clean.encode('utf-8'), pw_hash.encode('utf-8')):
            print(f"[AUTH] Contraseña incorrecta para usuario '{username}'")
            return None
    except Exception as e:
        print(f"[AUTH] Error al verificar hash bcrypt para '{username}': {e}")
        return None

    # Extraer perfil y permisos finales combinados
    final_username = str((user or {}).get('username') or (cuenta_db or {}).get('username') or u_clean).strip().lower()
    role = (cuenta_db or {}).get('role') or (user or {}).get('role', 'contador')
    nombre = (cuenta_db or {}).get('nombre') or (user or {}).get('nombre', final_username)
    plan_id = (cuenta_db or {}).get('plan_id') or (user or {}).get('plan_id', 'master' if role == 'admin' else 'despacho')
    limite = (cuenta_db or {}).get('limite_facturas_mes') or (user or {}).get('limite_facturas_mes', 999999 if role == 'admin' else 3000)
    max_cli = (cuenta_db or {}).get('max_clientes') or (user or {}).get('max_clientes', 999999 if role == 'admin' else 9999)
    raw_activo = (cuenta_db or {}).get('activo') if cuenta_db and 'activo' in cuenta_db else (user or {}).get('activo', 1)
    activo = 1 if raw_activo is None else int(raw_activo)

    if activo == 0:
        return {'error': 'CUENTA_SUSPENDIDA', 'username': final_username}

    suscripcion_hasta = (cuenta_db or {}).get('suscripcion_hasta') or (user or {}).get('suscripcion_hasta') or ''
    if role != 'admin' and suscripcion_hasta:
        try:
            from datetime import datetime, date
            exp_date = datetime.strptime(str(suscripcion_hasta)[:10], '%Y-%m-%d').date()
            if date.today() > exp_date:
                return {
                    'error': 'SUSCRIPCION_VENCIDA',
                    'username': final_username,
                    'fecha_vencimiento': exp_date.strftime('%d/%m/%Y')
                }
        except Exception as e:
            print(f"[AUTH] Error comprobando suscripcion_hasta '{suscripcion_hasta}': {e}")

    facturas_mes = (cuenta_db or {}).get('facturas_mes', 0)

    return {
        'username': final_username,
        'role': role,
        'nombre': nombre,
        'plan_id': plan_id,
        'limite_facturas_mes': limite,
        'facturas_mes': facturas_mes,
        'max_clientes': max_cli,
        'suscripcion_hasta': suscripcion_hasta,
        'activo': activo
    }


def validate_n8n_token(req):
    """
    Valida el token interno de n8n (header X-N8N-Token) contra N8N_INTERNAL_SECRET.

    - Sin valor por defecto: si la variable no esta definida, se rechaza todo.
    - Comparacion en tiempo constante (hmac.compare_digest).
    - NO se acepta por IP de origen: detras de Caddy remote_addr siempre es la
      IP privada del proxy, asi que ese criterio no filtraria nada.
    """
    import hmac
    expected = os.environ.get('N8N_INTERNAL_SECRET', '')
    if not expected:
        return False
    got = req.headers.get('X-N8N-Token', '')
    return hmac.compare_digest(got.encode('utf-8'), expected.encode('utf-8'))


# ══════════════════════════════════════════════════════════════════════════
#  Recuperación de contraseña por correo (código de 6 dígitos, 15 min)
# ══════════════════════════════════════════════════════════════════════════

RESET_CODE_TTL_MINUTES = 15
RESET_MAX_ATTEMPTS = 5
_RESET_ISO = '%Y-%m-%dT%H:%M:%SZ'


def _hash_reset_code(username: str, code: str) -> str:
    clean_u = str(username or '').strip().lower()
    clean_c = ''.join(ch for ch in str(code or '') if ch.isdigit())
    return hashlib.sha256(f"fm-pwd-reset|{clean_u}|{clean_c}".encode('utf-8')).hexdigest()


def _find_account_for_reset(conn, identifier: str):
    ident = str(identifier or '').strip().lower()
    if not ident:
        return None
    row = conn.execute(
        "SELECT username, nombre, email, activo FROM cuentas "
        "WHERE LOWER(TRIM(username)) = ? OR (email != '' AND LOWER(TRIM(email)) = ?)",
        (ident, ident)
    ).fetchone()
    if not row:
        return None
    d = dict(row)
    if d.get('activo') is not None and int(d['activo']) == 0:
        return None
    return d


def request_password_reset(identifier: str, db_path=None) -> dict:
    """
    Genera un código de 6 dígitos (15 min, un solo uso) y lo envía al correo registrado
    de la cuenta. Nunca revela si la cuenta existe o no hacia el exterior.
    """
    import db as database
    from services.fe_mail_service import send_transactional_email, EMAIL_RE

    now = datetime.now(timezone.utc)
    expires = now + timedelta(minutes=RESET_CODE_TTL_MINUTES)

    with database.get_db(db_path) as conn:
        acc = _find_account_for_reset(conn, identifier)
        if not acc:
            return {'dispatched': False}
        email = str(acc.get('email') or '').strip()
        if not email or not EMAIL_RE.match(email):
            return {'dispatched': False}

        username = str(acc['username']).strip().lower()
        code = f"{secrets.randbelow(1000000):06d}"
        code_hash = _hash_reset_code(username, code)

        # Invalidar códigos anteriores sin usar
        conn.execute("UPDATE password_reset_codes SET used = 1 WHERE username = ? AND used = 0", (username,))
        conn.execute(
            "INSERT INTO password_reset_codes (id, username, code_hash, expires_at, used, attempts, created_at) "
            "VALUES (?, ?, ?, ?, 0, 0, ?)",
            (str(uuid.uuid4()), username, code_hash, expires.strftime(_RESET_ISO), now.strftime(_RESET_ISO))
        )
        database.insert_audit_log(conn, 'auth_password_reset_requested', username, 'cuenta', username,
                                  {'vence': expires.strftime(_RESET_ISO)})

    nombre = acc.get('nombre') or username
    asunto = "FACTURAMI - Código de recuperación de contraseña"
    texto = (
        f"Hola {nombre},\n\n"
        f"Recibimos una solicitud para restablecer la contraseña de tu cuenta ({username}) en FACTURAMI.\n\n"
        f"Tu código de verificación es: {code}\n\n"
        f"Este código vence en {RESET_CODE_TTL_MINUTES} minutos y es de un solo uso.\n"
        f"Si no solicitaste este cambio, puedes ignorar este correo con tranquilidad."
    )
    html = (
        f"<div style='font-family:Segoe UI,Arial,sans-serif;max-width:520px;margin:auto;padding:24px;"
        f"background:#f8fafc;border-radius:12px;border:1px solid #e2e8f0;color:#0f172a;'>"
        f"<h2 style='margin:0 0 8px;color:#0f766e;'>Recuperación de contraseña</h2>"
        f"<p style='font-size:14px;color:#334155;'>Hola <strong>{nombre}</strong>, usa el siguiente código para "
        f"restablecer la contraseña de tu cuenta <code>{username}</code>:</p>"
        f"<div style='font-size:28px;font-weight:800;letter-spacing:6px;text-align:center;padding:14px;"
        f"background:#0f172a;color:#fff;border-radius:10px;margin:18px 0;'>{code}</div>"
        f"<p style='font-size:12px;color:#64748b;'>Válido por {RESET_CODE_TTL_MINUTES} minutos · Un solo uso. "
        f"Si no solicitaste este cambio, ignora este mensaje.</p></div>"
    )
    send_transactional_email(email, asunto, texto, html, db_path=db_path)
    return {'dispatched': True, 'username': username}


def confirm_password_reset(identifier: str, code: str, new_password: str, db_path=None) -> dict:
    """Valida el código de 6 dígitos y actualiza la contraseña en SQLite y users.json."""
    import hmac
    import db as database

    pwd = str(new_password or '').strip()
    if len(pwd) < 8:
        raise ValueError('La nueva contraseña debe tener al menos 8 caracteres')

    clean_code = ''.join(ch for ch in str(code or '') if ch.isdigit())
    if len(clean_code) != 6:
        raise ValueError('Código inválido o vencido')

    now = datetime.now(timezone.utc)
    with database.get_db(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        acc = _find_account_for_reset(conn, identifier)
        if not acc:
            raise ValueError('Código inválido o vencido')
        username = str(acc['username']).strip().lower()

        row = conn.execute(
            "SELECT * FROM password_reset_codes WHERE username = ? AND used = 0 ORDER BY created_at DESC LIMIT 1",
            (username,)
        ).fetchone()
        if not row:
            raise ValueError('Código inválido o vencido')

        exp = datetime.strptime(row['expires_at'], _RESET_ISO).replace(tzinfo=timezone.utc)
        if exp < now or int(row['attempts'] or 0) >= RESET_MAX_ATTEMPTS:
            conn.execute("UPDATE password_reset_codes SET used = 1 WHERE id = ?", (row['id'],))
            raise ValueError('Código inválido o vencido')

        expected_hash = _hash_reset_code(username, clean_code)
        if not hmac.compare_digest(expected_hash, str(row['code_hash'])):
            new_attempts = int(row['attempts'] or 0) + 1
            used_flag = 1 if new_attempts >= RESET_MAX_ATTEMPTS else 0
            conn.execute(
                "UPDATE password_reset_codes SET attempts = ?, used = ? WHERE id = ?",
                (new_attempts, used_flag, row['id'])
            )
            raise ValueError('Código inválido o vencido')

        new_hash = bcrypt.hashpw(pwd.encode('utf-8'), bcrypt.gensalt()).decode('utf-8')
        conn.execute(
            "UPDATE cuentas SET password_hash = ?, updated_at = datetime('now','localtime') WHERE LOWER(TRIM(username)) = ?",
            (new_hash, username)
        )
        conn.execute("UPDATE password_reset_codes SET used = 1 WHERE username = ? AND used = 0", (username,))
        database.insert_audit_log(conn, 'auth_password_reset_completed', username, 'cuenta', username, {})

    # Sincronizar users.json si el usuario también existe allí
    try:
        from services.users_store import load_users, save_users
        users = load_users(USERS_FILE)
        changed = False
        for u in users:
            if (u.get('username') or '').strip().lower() == username:
                u['password_hash'] = new_hash
                changed = True
        if changed:
            save_users(USERS_FILE, users)
    except Exception:
        pass

    return {'ok': True, 'username': username}
