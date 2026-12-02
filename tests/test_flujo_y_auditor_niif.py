import os
import tempfile
import shutil
from pathlib import Path
from playwright.sync_api import sync_playwright

import db as database
from services import contabilidad_service as cs

HTML_URI = Path(os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "FACTURAMI.html"))).as_uri()


def test_flujo_de_efectivo_y_auditor_niif_ui():
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        page_errors = []
        page.on("pageerror", lambda err: page_errors.append(str(err)))

        page.goto(HTML_URI, wait_until="domcontentloaded")

        # 1. Configurar empresa PJ con operaciones completas en Enero y Febrero 2026
        res = page.evaluate("""() => {
            activeClient = { id: '3101999111', name: 'Inversiones NIIF S.A.', type: 'PJ' };
            document.getElementById('anioSel').value = '2026';
            document.getElementById('mesSel').value = 'Enero';

            resetMods({
                ingresos: {
                    rows: [
                        // Enero: Venta contado 500,000 + 65,000 IVA = 565,000
                        { id: 'ing_1', fecha: '2026-01-10', doc: 'FE-001', tipo: 'Contado', l: 'Servicios', ns: 0, ex: 0, c05: 0, c1: 0, c2: 0, c4: 0, c8: 0, c13: 500000 },
                        // Enero: Nota de Crédito 50,000 + 6,500 IVA = -56,500 (NO debe clasificarse como venta a crédito)
                        { id: 'ing_2', fecha: '2026-01-12', doc: 'NC-001', tipo: 'Nota de Credito', l: 'Devolución', ns: 0, ex: 0, c05: 0, c1: 0, c2: 0, c4: 0, c8: 0, c13: 50000 },
                        // Febrero: Venta contado 300,000 + 39,000 IVA = 339,000
                        { id: 'ing_3', fecha: '2026-02-05', doc: 'FE-002', tipo: 'Contado', l: 'Servicios Feb', ns: 0, ex: 0, c05: 0, c1: 0, c2: 0, c4: 0, c8: 0, c13: 300000 }
                    ]
                },
                compras: {
                    rows: [
                        // Enero: Compra contado 200,000 + 26,000 IVA = 226,000
                        { id: 'com_1', fecha: '2026-01-15', doc: 'COM-001', tipo: 'Contado', l: 'Insumos', ns: 0, ex: 0, c05: 0, c1: 0, c2: 0, c4: 0, c8: 0, c13: 200000 }
                    ]
                }
            });

            // Aporte inicial de Capital Social: 1,000,000 (Dr Efectivo / Cr Capital Persona Jurídica)
            MODS.patrimonio.patrim['CAPITAL PERSONA JURIDICA'] = {
                balance: 0,
                movs: [{ fecha: '2026-01-02', doc: 'CAP-01', det: 'Aporte inicial de socios', monto: 1000000 }]
            };
            MODS.activos.cor['EFECTIVO Y EQUIVALENTE DE EFECTIVO'] = {
                balance: 0,
                movs: [
                    { fecha: '2026-01-02', doc: 'CAP-01', det: 'Aporte inicial de socios', monto: 1000000 },
                    { fecha: '2026-01-20', doc: 'AF-01', det: 'Compra de vehículo al contado', monto: -400000 }
                ]
            };
            MODS.activos.no_cor['VEHICULOS'] = {
                balance: 0,
                movs: [{ fecha: '2026-01-20', doc: 'AF-01', det: 'Compra vehículo', monto: 400000, depMensual: 10000, yrs: 5 }]
            };

            // Sincronizar contrapartidas operativas (Ingresos, NC y Compras)
            fmSincronizarContrapartidasOperativas(true);

            // Renderizar Flujo de Efectivo para Enero
            renderEfectivo();
            const eneUI = {
                dep: fmParseNum(document.getElementById('fe_dep').value),
                cxc: fmParseNum(document.getElementById('fe_cxc').value),
                cxp: fmParseNum(document.getElementById('fe_cxp').value),
                ao: fmParseNum(document.getElementById('fe_ao').textContent),
                ai: fmParseNum(document.getElementById('fe_ai').textContent),
                af_tot: fmParseNum(document.getElementById('fe_af_tot').textContent),
                inc: fmParseNum(document.getElementById('fe_inc').textContent),
                ini: fmParseNum(document.getElementById('fe_ini').value),
                fin: fmParseNum(document.getElementById('fe_fin').textContent),
                bg_ref: fmParseNum(document.getElementById('fe_bg_ref').textContent),
                ncEnCxc: (MODS.activos.cor['CUENTAS COMERCIALES POR COBRAR']?.movs || []).length
            };

            // Cambiar a Febrero: debe actualizar DOM sin arrastrar valores de Enero, y Feb.ini === Ene.fin
            feSeleccionarMes('Febrero');
            const febUI = {
                dep: fmParseNum(document.getElementById('fe_dep').value),
                ao: fmParseNum(document.getElementById('fe_ao').textContent),
                ai: fmParseNum(document.getElementById('fe_ai').textContent),
                af_tot: fmParseNum(document.getElementById('fe_af_tot').textContent),
                inc: fmParseNum(document.getElementById('fe_inc').textContent),
                ini: fmParseNum(document.getElementById('fe_ini').value),
                fin: fmParseNum(document.getElementById('fe_fin').textContent),
                bg_ref: fmParseNum(document.getElementById('fe_bg_ref').textContent)
            };

            // Auditar NIIF en estado limpio (Enero)
            document.getElementById('mesSel').value = 'Enero';
            const auditOk = fmAuditarConfiguracionContable();

            // Inyectar descuadre real: registrar un Activo Fijo de 250,000 sin contrapartida en Capital ni Efectivo
            MODS.activos.no_cor['MAQUINARIA Y HERRAMIENTAS'] = {
                balance: 0,
                movs: [{ fecha: '2026-01-25', doc: 'MAQ-1', det: 'Maquinaria apertura', monto: 250000, depMensual: 0, yrs: 0 }]
            };
            const auditDesc = fmAuditarConfiguracionContable();
            fmAuditUltimoResultado = auditDesc;

            // Aplicar el asiento sugerido en 1 clic -> DEBE cuadrar el balance a 0.00 en CAPITAL PERSONA JURIDICA
            fmAplicarAsientoSugeridoAuditor();
            const auditPost = fmAuditarConfiguracionContable();

            // Verificar que el auditor detecta un asiento descuadrado en Libro Diario (CRZ-01)
            MODS.asientos.push({
                id: 'asnt_bad',
                estado: 'valido',
                total_debe: 1000,
                total_haber: 500,
                lineas: [
                    { cuenta_codigo: '1.1.1.01', debito: 1000, credito: 0 },
                    { cuenta_codigo: '3.1.1.01', debito: 0, credito: 500 }
                ]
            });
            const auditBadEntry = fmAuditarConfiguracionContable();

            return { eneUI, febUI, auditOk, auditDesc, auditPost, auditBadEntry };
        }""")

        # ── Verificaciones Flujo de Efectivo Enero ──
        # Nota de Crédito NO fue a CxC
        assert res["eneUI"]["ncEnCxc"] == 0, res["eneUI"]
        # Sin bug x100: dep = 10,000 exactos
        assert abs(res["eneUI"]["dep"] - 10000.0) < 0.01, res["eneUI"]
        # Enero cash flows:
        #   FAO = (500k - 50k - 200k - 10k dep) + 10k dep - 26k (IVA sop) + (65k - 6.5k IVA dev) = 240k + 10k - 26k + 58.5k = 282,500
        #   (= 565,000 - 56,500 - 226,000 = 282,500 EXACT!)
        assert abs(res["eneUI"]["ao"] - 282500.0) < 0.01, res["eneUI"]
        assert abs(res["eneUI"]["ai"] - (-400000.0)) < 0.01, res["eneUI"]
        assert abs(res["eneUI"]["af_tot"] - 1000000.0) < 0.01, res["eneUI"]
        assert abs(res["eneUI"]["ini"] - 0.0) < 0.01, res["eneUI"]
        assert abs(res["eneUI"]["fin"] - 882500.0) < 0.01, res["eneUI"]
        assert abs(res["eneUI"]["bg_ref"] - 882500.0) < 0.01, res["eneUI"]

        # ── Verificaciones Flujo de Efectivo Febrero (continuidad exacta sin arrastrar inputs viejos) ──
        assert abs(res["febUI"]["ini"] - 882500.0) < 0.01, res["febUI"]
        assert abs(res["febUI"]["ao"] - 339000.0) < 0.01, res["febUI"]
        assert abs(res["febUI"]["ai"] - 0.0) < 0.01, res["febUI"]
        assert abs(res["febUI"]["af_tot"] - 0.0) < 0.01, res["febUI"]
        assert abs(res["febUI"]["fin"] - 1221500.0) < 0.01, res["febUI"]
        assert abs(res["febUI"]["bg_ref"] - 1221500.0) < 0.01, res["febUI"]

        # ── Verificaciones Auditor NIIF ──
        assert res["auditOk"]["estado_general"] == "CORRECTO", res["auditOk"]
        assert res["auditOk"]["cuadre"]["cuadrado"] is True, res["auditOk"]
        assert abs(res["auditOk"]["conciliacion_efectivo"]["diferencia"]) < 0.05, res["auditOk"]
        assert len(res["auditOk"]["verificacion_contrapartidas"]) == 0, res["auditOk"]

        # Descuadre detectado y corregido en 1 clic
        assert res["auditDesc"]["cuadre"]["cuadrado"] is False, res["auditDesc"]
        assert abs(res["auditDesc"]["cuadre"]["diferencia"] - 250000.0) < 0.01, res["auditDesc"]
        assert res["auditPost"]["cuadre"]["cuadrado"] is True, res["auditPost"]
        assert abs(res["auditPost"]["cuadre"]["diferencia"]) < 0.05, res["auditPost"]

        # Asiento descuadrado detectado por regla real CRZ-01
        crz_ids = [h["id"] for h in res["auditBadEntry"]["hallazgos"]]
        assert "CRZ-01" in crz_ids, res["auditBadEntry"]

        assert not page_errors, f"JS errors: {page_errors}"
        browser.close()


def test_backend_auditor_niif_sin_hardcode_y_reglas_reales():
    tmp_dir = tempfile.mkdtemp(prefix="facturami_niif_audit_")
    tmp_db = os.path.join(tmp_dir, "audit.db")
    try:
        database.init_db(tmp_db)
        # 1. Cliente 504470991 ya NO debe devolver datos hardcodeados (8,025,000)
        bg = cs.get_balance_general("504470991", "2026-10-31", db_path=tmp_db)
        assert bg["activo"]["total_activo_neto"] == 0.0, bg
        assert bg["cuadrado"] is True, bg

        # 2. Insertar un asiento descuadrado en BD y confirmar que auditar_configuracion_contable lo detecta (CRZ-01)
        with database.get_db(tmp_db) as conn:
            conn.execute("""
                INSERT INTO clientes (id, tipo, nombre, cuenta_id)
                VALUES ('504470991', 'PF', 'Cliente Test', 'facturami1')
            """)
            conn.execute("""
                INSERT INTO asientos (id, num_asiento, cliente_id, fecha_contable, tipo_operacion, concepto, total_debe, total_haber, estado)
                VALUES ('asnt_bad_1', 1, '504470991', '2026-05-01', 'ajuste', 'Asiento roto', 10000.0, 4000.0, 'valido')
            """)
            conn.execute("""
                INSERT INTO asiento_lineas (asiento_id, cuenta_codigo, cuenta_nombre, debito, credito)
                VALUES ('asnt_bad_1', '1.1.1.01', 'Caja General', 10000.0, 0.0),
                       ('asnt_bad_1', '3.1.1.01', 'Capital Social', 0.0, 4000.0)
            """)

        audit = cs.auditar_configuracion_contable("504470991", "2026-10-31", db_path=tmp_db)
        assert audit["estado_general"] == "CON_ERRORES_CRITICOS", audit
        ids = [h["id"] for h in audit["hallazgos"]]
        assert "AUT-01" in ids and "CRZ-01" in ids, audit
        assert audit["conciliacion_efectivo"]["variacion_sistema"] == 10000.0, audit
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
