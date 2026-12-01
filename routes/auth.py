"""
FACTURAMI - Rutas de Autenticacion.
Blueprint: /api/login, /api/auth/*
"""
import time
from collections import defaultdict
from flask import Blueprint, request
from flask_jwt_extended import jwt_required, create_access_token, get_jwt_identity

from errors import success, error, handle_errors, validate, ValidationError
from schemas import LOGIN_SCHEMA
from services.auth_service import authenticate, request_password_reset, confirm_password_reset
from services.authz import auth_required

auth_bp = Blueprint('auth', __name__)

# ── Protección contra Fuerza Bruta en Login ───────────────────────────
_FAILED_LOGINS = defaultdict(list)
_MAX_FAILURES = 5
_LOCKOUT_SECONDS = 900  # 15 minutos

def _get_client_ip():
    """Obtiene la IP real del cliente considerando proxies (Caddy, Cloudflare)."""
    return request.headers.get('X-Forwarded-For', request.headers.get('X-Real-IP', request.remote_addr or '127.0.0.1')).split(',')[0].strip()


@auth_bp.route('/api/login', methods=['POST'])
@handle_errors
def login():
    """POST /api/login - Autentica usuario y devuelve token JWT con proteccion contra fuerza bruta."""
    ip = _get_client_ip()
    now = time.time()

    # Limpiar intentos viejos
    _FAILED_LOGINS[ip] = [t for t in _FAILED_LOGINS[ip] if now - t < _LOCKOUT_SECONDS]

    if len(_FAILED_LOGINS[ip]) >= _MAX_FAILURES:
        tiempo_restante = int((_LOCKOUT_SECONDS - (now - _FAILED_LOGINS[ip][0])) / 60) + 1
        return error(f'Demasiados intentos fallidos. IP bloqueada temporalmente por {tiempo_restante} minutos.', 429)

    data = request.get_json(force=True, silent=True)
    if not data:
        return error('Se requiere un body JSON', 400)

    try:
        cleaned = validate(data, LOGIN_SCHEMA)
    except ValidationError as e:
        return error(e.message, 400)

    user = authenticate(cleaned['username'], cleaned['password'])
    if not user:
        _FAILED_LOGINS[ip].append(now)
        intentos_restantes = _MAX_FAILURES - len(_FAILED_LOGINS[ip])
        if intentos_restantes > 0:
            return error(f'Credenciales invalidas. Quedan {intentos_restantes} intento(s) antes del bloqueo.', 401)
        else:
            return error('Credenciales invalidas. Has alcanzado el limite de intentos. Espera 15 minutos.', 429)

    # Login exitoso: limpiar historial de intentos fallidos
    _FAILED_LOGINS.pop(ip, None)

    if isinstance(user, dict):
        if user.get('error') == 'CUENTA_SUSPENDIDA':
            return error('Tu cuenta ha sido pausada o suspendida. Por favor contacta al administrador.', 403)
        if user.get('error') == 'SUSCRIPCION_VENCIDA':
            fv = user.get('fecha_vencimiento', '')
            msg = f'Tu suscripción ha vencido{(" el " + fv) if fv else ""}. Por favor contacta al administrador para renovar o habilitar tu acceso.'
            return error(msg, 403)

    canonical_username = str(user['username']).strip().lower()
    token = create_access_token(
        identity=canonical_username,
        additional_claims={'role': user['role']}
    )

    print(f"[AUTH] Login exitoso: {canonical_username} ({user['role']})")
    return success({
        'token': token,
        'user': user
    })


@auth_bp.route('/api/auth/verify', methods=['GET'])
@auth_required
@handle_errors
def verify_token():
    """GET /api/auth/verify - Verifica que un token JWT siga valido y la cuenta siga activa."""
    current_user = get_jwt_identity()
    return success({'user': current_user})


_RESET_REQUESTS = defaultdict(list)


@auth_bp.route('/api/auth/forgot-password', methods=['POST'])
@handle_errors
def forgot_password():
    """POST /api/auth/forgot-password - Envía código de recuperación por correo (respuesta siempre genérica)."""
    ip = _get_client_ip()
    now = time.time()
    _RESET_REQUESTS[ip] = [t for t in _RESET_REQUESTS[ip] if now - t < _LOCKOUT_SECONDS]
    if len(_RESET_REQUESTS[ip]) >= _MAX_FAILURES:
        return error('Demasiadas solicitudes de recuperación. Intenta de nuevo en unos minutos.', 429)
    _RESET_REQUESTS[ip].append(now)

    data = request.get_json(force=True, silent=True) or {}
    identifier = str(data.get('identifier') or data.get('username') or data.get('email') or '').strip()
    if not identifier:
        return error('Ingresa tu usuario o correo electrónico.', 400)

    try:
        request_password_reset(identifier)
    except Exception as e:
        print(f"[AUTH] Aviso en forgot-password: {e}")

    # Respuesta siempre genérica para no revelar qué cuentas existen
    return success(message='Si la cuenta existe y tiene un correo registrado, recibirás un código de 6 dígitos en los próximos minutos.')


@auth_bp.route('/api/auth/reset-password', methods=['POST'])
@handle_errors
def reset_password():
    """POST /api/auth/reset-password - Restablece la contraseña validando el código de 6 dígitos."""
    ip = _get_client_ip()
    now = time.time()
    _FAILED_LOGINS[ip] = [t for t in _FAILED_LOGINS[ip] if now - t < _LOCKOUT_SECONDS]
    if len(_FAILED_LOGINS[ip]) >= _MAX_FAILURES:
        return error('Demasiados intentos fallidos. Espera unos minutos antes de intentar nuevamente.', 429)

    data = request.get_json(force=True, silent=True) or {}
    identifier = str(data.get('identifier') or data.get('username') or data.get('email') or '').strip()
    code = str(data.get('code') or '').strip()
    new_password = str(data.get('new_password') or data.get('password') or '').strip()

    if not identifier or not code or not new_password:
        return error('Completa usuario/correo, código de 6 dígitos y nueva contraseña.', 400)

    try:
        confirm_password_reset(identifier, code, new_password)
    except ValueError as ve:
        _FAILED_LOGINS[ip].append(now)
        return error(str(ve), 400)

    _FAILED_LOGINS.pop(ip, None)
    return success(message='Contraseña actualizada correctamente. Ya puedes iniciar sesión.')
