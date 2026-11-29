"""
Prueba E2E en navegador real (Playwright) para la interfaz de accesos compartidos y transferencia de perfil.
"""
import json
import os
from urllib.parse import unquote
from playwright.sync_api import sync_playwright

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HTML_PATH = os.path.join(BASE_DIR, 'FACTURAMI.html').replace('\\', '/')
PAGE_URL = f"file:///{HTML_PATH}"


def test_ui_accesos_y_canje_codigo():
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context()
        page = context.new_page()

        js_errors = []
        page.on("pageerror", lambda err: js_errors.append(str(err)))

        state = {
            "role_view": "owner",  # owner -> redeem -> shared_member
            "revoked": False,
            "invites": []
        }

        def handle_login(route):
            body = json.loads(route.request.post_data or '{}')
            username = body.get('username', 'marcos')
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({
                    "ok": True,
                    "token": "mock.jwt.token",
                    "user": {"username": username, "nombre": username.title(), "role": "contador"}
                })
            )

        def handle_pull(route):
            url = unquote(route.request.url)
            is_shared = state["role_view"] == "shared_member"
            clients = [{
                "id": "504470991",
                "name": "Marcos Perfil",
                "type": "PF",
                "tel": "88888888",
                "mail": "marcos@test.cr",
                "dir": "San Jose",
                "shared": is_shared,
                "access_role": "contador" if is_shared else "propietario"
            }]
            if "contador_nuevo" in url and state["role_view"] == "before_redeem":
                clients = []
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({"ok": True, "data": {"f_clients": clients, "f_theme": "dark"}})
            )

        def handle_access_company(route):
            if route.request.method == "GET":
                members = [] if state["revoked"] else [{
                    "username": "contador_nuevo",
                    "nombre": "Contador Nuevo",
                    "role": "contador",
                    "activo": 1,
                    "created_at": "2026-11-29 13:00:00"
                }]
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps({
                        "ok": True,
                        "data": {
                            "owner": "marcos",
                            "members": members,
                            "pending_invites": state["invites"]
                        }
                    })
                )

        def handle_create_invite(route):
            body = json.loads(route.request.post_data or '{}')
            kind = body.get("kind")
            inv = {
                "id": "inv-1",
                "kind": kind,
                "code": "ABCD-EFGH-JKMN",
                "expires_at": "2026-12-01T13:00:00Z"
            }
            state["invites"] = [inv]
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({"ok": True, "data": inv})
            )

        def handle_revoke_member(route):
            state["revoked"] = True
            route.fulfill(status=200, content_type="application/json", body=json.dumps({"ok": True}))

        def handle_redeem(route):
            body = json.loads(route.request.post_data or '{}')
            assert body.get("code") == "ABCD-EFGH-JKMN"
            state["role_view"] = "shared_member"
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({
                    "ok": True,
                    "data": {"kind": "accountant_access", "company_id": "504470991", "company_name": "Marcos Perfil"}
                })
            )

        page.route("**/api/login", handle_login)
        page.route("**/api/sync/pull*", handle_pull)
        page.route("**/api/sync/push", lambda r: r.fulfill(status=200, content_type="application/json", body='{"ok":true}'))
        page.route("**/api/access/company/504470991", handle_access_company)
        page.route("**/api/access/company/504470991/members/*", handle_revoke_member)
        page.route("**/api/access/invites", handle_create_invite)
        page.route("**/api/access/redeem", handle_redeem)
        page.on("dialog", lambda d: d.accept())

        page.goto(PAGE_URL, wait_until="domcontentloaded")
        page.fill("#u_name", "marcos")
        page.fill("#u_pass", "secret123")
        page.click(".btn-login-primary")
        page.wait_for_timeout(700)

        # 1. Vista lista de clientes muestra botón Agregar con Código
        assert page.locator("#btn-redeem-invite-open").is_visible()
        page.locator(".client-card").first.click()
        page.wait_for_timeout(700)

        # 2. Propietario ve Accesos y Permisos, Editar y Borrar
        assert page.locator("#btn-mine-menu-access").is_visible()
        assert page.locator("#btn-mine-menu-edit").is_visible()
        assert page.locator("#btn-mine-menu-delete").is_visible()
        assert not page.locator("#menu-shared-banner").is_visible()

        # 3. Abrir modal de accesos, generar código y revocar miembro
        page.click("#btn-mine-menu-access")
        page.wait_for_timeout(300)
        assert page.locator("#fm-modal-access-manager").is_visible()
        assert "contador_nuevo" in page.locator("#fm-access-members-list").inner_text()
        page.click("text=Dar acceso a Contador")
        page.wait_for_timeout(300)
        assert page.locator("#fm-generated-invite-code").inner_text().strip() == "ABCD-EFGH-JKMN"
        page.click("text=Revocar acceso")
        page.wait_for_timeout(300)
        assert "Ningún contador" in page.locator("#fm-access-members-list").inner_text()
        page.click("#fm-modal-access-manager button:has-text('Cerrar')")
        page.wait_for_timeout(200)

        # 4. Canjear código como contador nuevo y comprobar vista compartida restringida
        page.click("text=Cambiar Cliente")
        page.wait_for_timeout(400)
        state["role_view"] = "before_redeem"
        page.click("#btn-redeem-invite-open")
        page.wait_for_timeout(200)
        page.fill("#fm-redeem-code-input", "abcdefghjkmn")
        assert page.locator("#fm-redeem-code-input").input_value() == "ABCD-EFGH-JKMN"
        page.click("#btn-submit-redeem-invite")
        page.wait_for_timeout(700)

        assert "Compartido" in page.locator("#client-grid-list").inner_text()
        page.locator(".client-card").first.click()
        page.wait_for_timeout(700)
        assert page.locator("#menu-shared-banner").is_visible()
        assert not page.locator("#btn-mine-menu-access").is_visible()
        assert not page.locator("#btn-mine-menu-edit").is_visible()
        assert not page.locator("#btn-mine-menu-delete").is_visible()

        assert js_errors == [], f"Errores JS detectados: {js_errors}"
        browser.close()
