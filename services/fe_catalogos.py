"""
FACTURAMI - Catálogos oficiales del Ministerio de Hacienda (estructura v4.4).
=============================================================================
Fuente de verdad ÚNICA para los códigos que viajan en el XML. Verificados contra el XSD oficial
v4.4 (FacturaElectronica_V4.4.xsd, Resolución MH-DGT-RES-0027-2024):

  - CondicionVenta : 02 = Crédito (06 es "Arrendamiento en función financiera", NO crédito).
  - TipoMedioPago  : 04 = Transferencia/depósito bancario, 06 = SINPE MÓVIL, 07 = Plataforma digital.
  - CodigoTarifaIVA: 01 0%, 02 1%, 03 2%, 04 4%, 05 0% trans., 06 4% trans., 07 8% trans.,
                     08 13%, 09 0.5%, 10 exenta, 11 0% sin derecho a crédito.
"""

CONDICIONES_VENTA = {
    '01': 'Contado',
    '02': 'Crédito',
    '03': 'Consignación',
    '04': 'Apartado',
    '05': 'Arrendamiento con opción de compra',
    '06': 'Arrendamiento en función financiera',
    '07': 'Cobro a favor de un tercero',
    '08': 'Servicios prestados al Estado a crédito',
    '10': 'Venta a crédito en IVA hasta 90 días (Art. 27 LIVA)',
    '12': 'Venta mercancía no nacionalizada',
    '13': 'Venta bienes usados no contribuyente',
    '14': 'Arrendamiento operativo',
    '15': 'Arrendamiento financiero',
    '99': 'Otros',
}

# Condiciones que generan plazo de crédito y Cuenta por Cobrar
CONDICIONES_CREDITO = ('02', '08', '10')

MEDIOS_PAGO = {
    '01': 'Efectivo',
    '02': 'Tarjeta',
    '03': 'Cheque',
    '04': 'Transferencia / depósito bancario',
    '05': 'Recaudado por terceros',
    '06': 'SINPE Móvil',
    '07': 'Plataforma digital',
    '99': 'Otros',
}

# Medios cuyo dinero ingresa a una cuenta bancaria (asientos contables y reportes)
MEDIOS_PAGO_BANCARIOS = ('03', '04', '06', '07')

# Código de tarifa → (descripción, porcentaje)
TARIFAS_IVA = {
    '01': ('Tarifa 0% (Art. 32 num. 1 RLIVA)', 0.0),
    '02': ('Tarifa reducida 1%', 1.0),
    '03': ('Tarifa reducida 2%', 2.0),
    '04': ('Tarifa reducida 4%', 4.0),
    '05': ('Transitorio 0%', 0.0),
    '06': ('Transitorio 4%', 4.0),
    '07': ('Tarifa transitoria 8%', 8.0),
    '08': ('Tarifa general 13%', 13.0),
    '09': ('Tarifa reducida 0.5%', 0.5),
    '10': ('Tarifa exenta', 0.0),
    '11': ('Tarifa 0% sin derecho a crédito', 0.0),
}

# Porcentaje → código preferido cuando el cliente solo informa el porcentaje
_CODIGO_POR_PORCENTAJE = {13.0: '08', 8.0: '07', 4.0: '04', 2.0: '03', 1.0: '02', 0.5: '09', 0.0: '01'}


def es_condicion_credito(condicion) -> bool:
    return str(condicion or '').strip() in CONDICIONES_CREDITO


def porcentaje_tarifa(codigo):
    """Porcentaje oficial de un código de tarifa IVA, o None si el código no existe."""
    item = TARIFAS_IVA.get(str(codigo or '').strip())
    return item[1] if item else None


def codigo_tarifa_por_porcentaje(porcentaje):
    """Código de tarifa para un porcentaje informado, o None si no corresponde a ninguna tarifa vigente."""
    try:
        return _CODIGO_POR_PORCENTAJE.get(round(float(porcentaje), 2))
    except (TypeError, ValueError):
        return None
