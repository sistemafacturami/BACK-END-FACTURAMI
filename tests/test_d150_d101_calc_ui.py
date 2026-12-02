import os
from pathlib import Path
from playwright.sync_api import sync_playwright

HTML_URI = Path(os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "FACTURAMI.html"))).as_uri()


def test_d150_iva_y_d101_renta_calculos_exactos():
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        page_errors = []
        page.on("pageerror", lambda err: page_errors.append(str(err)))

        page.goto(HTML_URI, wait_until="domcontentloaded")

        # Verificar que un cliente nuevo arranca 100% vacío (sin datos demo)
        init_counts = page.evaluate("""() => ({
            ing: MODS.ingresos.rows.length,
            com: MODS.compras.rows.length,
            gas: MODS.gastos.rows.length,
            cos: MODS.costos.rows.length,
            obr: MODS.obras.rows.length,
            txs: TXS.length
        })""")
        assert init_counts == {"ing": 0, "com": 0, "gas": 0, "cos": 0, "obr": 0, "txs": 0}, init_counts

        # ── 1. PROBAR D-150 IVA CON DATOS REALES (incluyendo 13%, 8%, 4%, Exentas y Nota de Crédito) ──
        d150_res = page.evaluate("""() => {
            activeClient = { id: '3101555666', name: 'Empresa Prueba S.A.', type: 'PJ' };
            document.getElementById('anioSel').value = '2026';
            document.getElementById('mesSel').value = 'Junio';

            resetMods({
                ingresos: {
                    rows: [
                        // Gravadas 13%: 1,000,000 -> IVA 130,000
                        { fecha: '2026-06-05', tipo: 'Contado', l: 'Venta A', ns: 0, ex: 0, c05: 0, c1: 0, c2: 0, c4: 0, c8: 0, c13: 1000000 },
                        // Gravadas 8%: 200,000 -> IVA 16,000
                        { fecha: '2026-06-10', tipo: 'Contado', l: 'Obra 8%', ns: 0, ex: 0, c05: 0, c1: 0, c2: 0, c4: 0, c8: 200000, c13: 0 },
                        // Nota de Crédito 13%: -100,000 -> IVA -13,000
                        { fecha: '2026-06-12', tipo: 'Nota de Credito', l: 'NC Venta A', ns: 0, ex: 0, c05: 0, c1: 0, c2: 0, c4: 0, c8: 0, c13: 100000 },
                        // Exentas: 300,000 (sin crédito -> factor proporcionalidad = 1,100,000 / 1,400,000)
                        { fecha: '2026-06-15', tipo: 'Contado', l: 'Venta Exenta', ns: 0, ex: 300000, c05: 0, c1: 0, c2: 0, c4: 0, c8: 0, c13: 0 },
                        // Otro mes (Enero) -> NO debe entrar al D-150 de Junio, SÍ al D-101 Anual
                        { fecha: '2026-01-20', tipo: 'Contado', l: 'Venta Enero', ns: 0, ex: 0, c05: 0, c1: 0, c2: 0, c4: 0, c8: 0, c13: 5000000 }
                    ]
                },
                compras: {
                    rows: [
                        // 13%: 400,000 -> IVA 52,000
                        { fecha: '2026-06-08', tipo: 'Contado', l: 'Compra Mat', ns: 0, ex: 50000, c05: 0, c1: 0, c2: 0, c4: 0, c8: 0, c13: 400000 },
                        // 8%: 100,000 -> IVA 8,000
                        { fecha: '2026-06-14', tipo: 'Contado', l: 'Subcontrato 8%', ns: 0, ex: 0, c05: 0, c1: 0, c2: 0, c4: 0, c8: 100000, c13: 0 }
                    ]
                },
                gastos: {
                    rows: [
                        // 13%: 100,000 -> IVA 13,000; 4%: 50,000 -> IVA 2,000
                        { fecha: '2026-06-18', tipo: 'Contado', l: 'Servicios', ns: 0, ex: 0, c05: 0, c1: 0, c2: 0, c4: 50000, c8: 0, c13: 100000 }
                    ]
                }
            });

            renderD150();
            const rep = fmObtenerDatosReporte();
            return {
                vt_gen: fmParseNum(document.getElementById('d_vt_gen').textContent),
                vt_grav: fmParseNum(document.getElementById('d_vt_grav').textContent),
                vt_imp: fmParseNum(document.getElementById('d_vt_imp').textContent),
                v8_i: fmParseNum(document.getElementById('d_v8_i').value),
                ct_tot: fmParseNum(document.getElementById('d_ct_tot').textContent),
                ct_civa: fmParseNum(document.getElementById('d_ct_civa').textContent),
                ct_isop: fmParseNum(document.getElementById('d_ct_isop').textContent),
                liq_deb: fmParseNum(document.getElementById('d_liq_deb').textContent),
                liq_cred: fmParseNum(document.getElementById('d_liq_cred').textContent),
                liq_neto: fmParseNum(document.getElementById('d_liq_neto').textContent),
                rep_d150: rep.d150
            };
        }""")

        # Junio Ventas: 1,000,000 - 100,000 (NC) = 900,000 @13% (117,000) + 200,000 @8% (16,000) = 1,100,000 gravadas, IVA = 133,000
        # + 300,000 exentas => Total ventas generales = 1,400,000
        assert abs(d150_res["vt_gen"] - 1400000.0) < 0.01, d150_res
        assert abs(d150_res["vt_grav"] - 1100000.0) < 0.01, d150_res
        assert abs(d150_res["v8_i"] - 16000.0) < 0.01, d150_res
        assert abs(d150_res["vt_imp"] - 133000.0) < 0.01, d150_res

        # Junio Compras + Gastos: 500,000 @13% (65,000) + 100,000 @8% (8,000) + 50,000 @4% (2,000) = 650,000 gravadas, IVA soportado = 75,000
        # + 50,000 exentas => Total compras = 700,000
        assert abs(d150_res["ct_tot"] - 700000.0) < 0.01, d150_res
        assert abs(d150_res["ct_civa"] - 650000.0) < 0.01, d150_res
        assert abs(d150_res["ct_isop"] - 75000.0) < 0.01, d150_res

        # Proporcionalidad Art. 32: 1,100,000 / 1,400,000 = 0.7857142857 -> IVA acreditable = 75,000 * (11/14) = 58,928.57
        expected_cred = round(75000.0 * (1100000.0 / 1400000.0), 2)
        expected_neto = round(133000.0 - expected_cred, 2)
        assert abs(d150_res["liq_cred"] - expected_cred) < 0.02, d150_res
        assert abs(d150_res["liq_neto"] - expected_neto) < 0.02, d150_res
        assert abs(d150_res["rep_d150"]["saldo"] - expected_neto) < 0.05, d150_res

        # ── 2. PROBAR D-101 RENTA ANUAL (PJ Pyme, PF Lucrativa y PJ > 119.174M al 30%) ──
        d101_pj = page.evaluate("""() => {
            // Aunque mesSel siga en 'Junio', D-101 debe consolidar TODO el año 2026 (Enero 5M + Junio 1.4M = 6.4M)
            MODS.activos.cor['EFECTIVO Y EQUIVALENTE DE EFECTIVO'] = { movs: [{ fecha: '2026-01-10', monto: 2500000, tipo: 'entrada' }] };
            MODS.activos.cor['INVENTARIOS'] = { movs: [{ fecha: '2026-02-10', monto: 800000, tipo: 'entrada' }] };
            MODS.activos.no_cor['VEHICULOS'] = { movs: [{ fecha: '2026-01-01', monto: 6000000, depMensual: 50000, yrs: 10, tipo: 'entrada' }] };
            MODS.pasivos.pas_cor['PROVEEDORES'] = { movs: [{ fecha: '2026-03-01', monto: 1000000, tipo: 'entrada' }] };

            renderD101();
            const rep = fmObtenerDatosReporte();
            return {
                c20: fmParseNum(document.getElementById('c20').value),
                c22: fmParseNum(document.getElementById('c22').value),
                c23: fmParseNum(document.getElementById('c23').value),
                c24: fmParseNum(document.getElementById('c24').textContent),
                c25: fmParseNum(document.getElementById('c25').value),
                c26: fmParseNum(document.getElementById('c26').textContent),
                c28: fmParseNum(document.getElementById('c28').value),
                c35: fmParseNum(document.getElementById('c35').textContent),
                c37: fmParseNum(document.getElementById('c37').value),
                c40: fmParseNum(document.getElementById('c40').textContent),
                c41: fmParseNum(document.getElementById('c41').value),
                c42: fmParseNum(document.getElementById('c42').value),
                c45: fmParseNum(document.getElementById('c45').textContent),
                c46: fmParseNum(document.getElementById('c46').textContent),
                c47: fmParseNum(document.getElementById('c47').value),
                c84: fmParseNum(document.getElementById('c84').textContent),
                rep_d101: rep.d101
            };
        }""")

        # Ventas anuales = 5,000,000 (Enero) + 1,400,000 (Junio) = 6,400,000
        assert abs(d101_pj["c28"] - 6400000.0) < 0.01, d101_pj
        assert abs(d101_pj["c35"] - 6400000.0) < 0.01, d101_pj
        # Compras anuales = 450,000 + 100,000 = 550,000; Gastos anuales = 150,000; Depreciación anual = 50,000 * 12 = 600,000
        assert abs(d101_pj["c37"] - 550000.0) < 0.01, d101_pj
        assert abs(d101_pj["c41"] - 150000.0) < 0.01, d101_pj
        assert abs(d101_pj["c42"] - 600000.0) < 0.01, d101_pj
        assert abs(d101_pj["c45"] - 1300000.0) < 0.01, d101_pj
        # Renta Neta = 6,400,000 - 1,300,000 = 5,100,000 -> PJ Pyme (<= 5,621,000) @ 5% = 255,000
        assert abs(d101_pj["c46"] - 5100000.0) < 0.01, d101_pj
        assert abs(d101_pj["c47"] - 255000.0) < 0.01, d101_pj
        assert abs(d101_pj["c84"] - 255000.0) < 0.01, d101_pj
        assert abs(d101_pj["rep_d101"]["c84"] - 255000.0) < 0.01, d101_pj
        # Balance General en D-101 (coherente con Activos y Pasivos registrados)
        assert d101_pj["c20"] > 0, d101_pj
        assert abs(d101_pj["c22"] - 800000.0) < 0.01, d101_pj
        assert d101_pj["c23"] > 0, d101_pj
        assert abs(d101_pj["c24"] - (d101_pj["c20"] + d101_pj["c22"] + d101_pj["c23"])) < 0.01, d101_pj
        assert abs(d101_pj["c26"] - (d101_pj["c24"] - d101_pj["c25"])) < 0.01, d101_pj

        # ── 3. VERIFICAR TRAMOS OFICIALES DECRETO 45333-H (2026) PARA PF Y PJ ──
        tramos = page.evaluate("""() => ({
            pf_exento: fmCalcularISRCostaRica(5000000, 8000000, 'PF').impuesto,
            pf_10m: fmCalcularISRCostaRica(10000000, 15000000, 'PF').impuesto,
            pj_pyme_10m: fmCalcularISRCostaRica(10000000, 40000000, 'PJ').impuesto,
            pj_grande_30: fmCalcularISRCostaRica(20000000, 150000000, 'PJ').impuesto
        })""")
        assert tramos["pf_exento"] == 0.0, tramos
        # PF 10M: (8,329,000-6,244,000)*0.10 + (10,000,000-8,329,000)*0.15 = 208,500 + 250,650 = 459,150
        assert abs(tramos["pf_10m"] - 459150.0) < 0.01, tramos
        # PJ Pyme 10M: 5,621,000*0.05 + (8,433,000-5,621,000)*0.10 + (10,000,000-8,433,000)*0.15 = 281,050 + 281,200 + 235,050 = 797,300
        assert abs(tramos["pj_pyme_10m"] - 797300.0) < 0.01, tramos
        # PJ Grande (>119.174M): 20,000,000 * 0.30 = 6,000,000
        assert abs(tramos["pj_grande_30"] - 6000000.0) < 0.01, tramos

        assert not page_errors, f"JS page errors: {page_errors}"
        browser.close()
