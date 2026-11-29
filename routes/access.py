"""
FACTURAMI - Rutas de acceso compartido a perfiles (invitaciones por codigo).
Blueprint: /api/access/*

  POST   /api/access/invites                              genera codigo (solo propietario)
  POST   /api/access/redeem                               canjea codigo (cualquier cuenta activa)
  GET    /api/access/company/<cid>                        miembros e invitaciones (solo propietario)
  DELETE /api/access/company/<cid>/members/<username>     revoca acceso (solo propietario)
  DELETE /api/access/company/<cid>/invites/<invite_id>    anula invitacion pendiente (solo propietario)

La identidad sale exclusivamente del JWT; nunca de datos enviados por el cliente.
"""
from flask import Blueprint, request
from flask_jwt_extended import get_jwt_identity

from errors import success, error, handle_errors
from services.authz import auth_required
import services.profile_access_service as access_service

access_bp = Blueprint('access', __name__)


def _body():
    data = request.get_json(force=True, silent=True)
    return data if isinstance(data, dict) else {}


@access_bp.route('/api/access/invites', methods=['POST'])
@auth_required
@handle_errors
def invites_create():
    body = _body()
    try:
        res = access_service.create_invite(
            get_jwt_identity(), str(body.get('company_id') or '').strip(), str(body.get('kind') or '').strip()
        )
    except access_service.AccessError as e:
        return error(str(e), e.status)
    return success({'data': res}, message='Codigo generado. Compartelo solo con la persona indicada')


@access_bp.route('/api/access/redeem', methods=['POST'])
@auth_required
@handle_errors
def invites_redeem():
    body = _body()
    try:
        res = access_service.redeem_invite(get_jwt_identity(), body.get('code'))
    except access_service.AccessError as e:
        return error(str(e), e.status)
    return success({'data': res}, message='Invitacion canjeada correctamente')


@access_bp.route('/api/access/company/<company_id>', methods=['GET'])
@auth_required
@handle_errors
def access_list(company_id):
    try:
        res = access_service.list_access(get_jwt_identity(), company_id)
    except access_service.AccessError as e:
        return error(str(e), e.status)
    return success({'data': res})


@access_bp.route('/api/access/company/<company_id>/members/<username>', methods=['DELETE'])
@auth_required
@handle_errors
def access_revoke_member(company_id, username):
    try:
        access_service.revoke_member(get_jwt_identity(), company_id, username)
    except access_service.AccessError as e:
        return error(str(e), e.status)
    return success(message='Acceso revocado')


@access_bp.route('/api/access/company/<company_id>/invites/<invite_id>', methods=['DELETE'])
@auth_required
@handle_errors
def access_revoke_invite(company_id, invite_id):
    try:
        access_service.revoke_invite(get_jwt_identity(), company_id, invite_id)
    except access_service.AccessError as e:
        return error(str(e), e.status)
    return success(message='Invitacion anulada')
