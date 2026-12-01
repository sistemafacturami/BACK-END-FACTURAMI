"""
FACTURAMI - Demonio y Servicio de Consulta Automática ante Hacienda (Poller Worker).
====================================================================================
Monitorea y sincroniza en segundo plano el estado de validación oficial de los comprobantes
electrónicos enviados al Ministerio de Hacienda de Costa Rica (de 'enviado' a 'aceptado' o 'rechazado').
Permite ejecución bajo demanda vía API, script cron y demonio en segundo plano (background thread).
"""
import logging
import os
import tempfile
import threading
import time

try:
    import fcntl
except ImportError:
    fcntl = None

import db as database
from services.fe_emission_service import sync_hacienda_status, EmissionError
from services.fe_receptor_service import sync_received_document_status, ReceptorError

logger = logging.getLogger('facturami.fe_poller')

_poller_thread = None
_poller_stop_event = threading.Event()
_poller_lock = threading.Lock()
_poller_lock_fp = None


def _acquire_poller_process_lock() -> bool:
    """
    Asegura que en despliegues multi-worker (ej. Gunicorn --workers 4 en Linux/Docker)
    únicamente UN worker arranque el hilo poller de Hacienda.
    """
    global _poller_lock_fp
    if fcntl is None:
        return True
    if _poller_lock_fp is not None:
        return True
    lock_path = os.environ.get(
        'FACTURAMI_POLLER_LOCK_FILE',
        os.path.join(tempfile.gettempdir(), 'facturami_hacienda_poller.lock')
    )
    try:
        fp = open(lock_path, 'w')
        fcntl.flock(fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        fp.write(str(os.getpid()))
        fp.flush()
        _poller_lock_fp = fp
        return True
    except OSError:
        try:
            fp.close()
        except Exception:
            pass
        return False


def _release_poller_process_lock():
    global _poller_lock_fp
    if _poller_lock_fp is not None:
        try:
            if fcntl is not None:
                fcntl.flock(_poller_lock_fp.fileno(), fcntl.LOCK_UN)
            _poller_lock_fp.close()
        except Exception:
            pass
        _poller_lock_fp = None


def poll_pending_hacienda_documents(company_id: str = None, limit: int = 50, db_path=None) -> dict:
    """
    Busca documentos en estados pendientes de confirmación ('enviado', 'recibido_hacienda', 'en_proceso', 'procesando')
    y consulta su estado oficial ante Hacienda para actualizar su XML de respuesta y estatus.
    """
    limit = max(1, min(int(limit or 50), 100))
    where = ["estado_comprobante IN ('enviado', 'recibido_hacienda', 'en_proceso', 'procesando')"]
    params = []

    if company_id:
        where.append("company_id = ?")
        params.append(str(company_id).strip())

    params.append(limit)
    sql = f"""
        SELECT id, company_id, consecutivo, clave_numerica, estado_comprobante
        FROM electronic_documents
        WHERE {' AND '.join(where)}
        ORDER BY created_at ASC
        LIMIT ?
    """

    with database.get_db(db_path) as conn:
        rows = conn.execute(sql, params).fetchall()

    consultados = 0
    aceptados = 0
    rechazados = 0
    pendientes = 0
    errores = 0
    detalles = []

    for r in rows:
        did = r['id']
        cid = r['company_id']
        consecutivo = r['consecutivo']
        consultados += 1

        try:
            doc_act = sync_hacienda_status(cid, did, actor='hacienda_poller', db_path=db_path)
            nuevo_est = doc_act.get('estado_comprobante')
            msg = doc_act.get('hacienda_mensaje', '')

            if nuevo_est == 'aceptado':
                aceptados += 1
            elif nuevo_est == 'rechazado':
                rechazados += 1
            else:
                pendientes += 1

            detalles.append({
                'id': did,
                'company_id': cid,
                'consecutivo': consecutivo,
                'estado': nuevo_est,
                'mensaje': msg
            })
        except EmissionError as e:
            errores += 1
            detalles.append({
                'id': did,
                'company_id': cid,
                'consecutivo': consecutivo,
                'estado': 'error',
                'mensaje': str(e)
            })
        except Exception as e_unexp:
            errores += 1
            detalles.append({
                'id': did,
                'company_id': cid,
                'consecutivo': consecutivo,
                'estado': 'error',
                'mensaje': f"Excepción en polling: {e_unexp}"
            })

    mr_res = poll_pending_received_documents(company_id=company_id, limit=limit, db_path=db_path)

    if consultados > 0 or mr_res['consultados'] > 0:
        try:
            with database.get_db(db_path) as conn:
                database.insert_audit_log(
                    conn, 'ventas_hacienda_poller_batch', 'system_poller', 'batch',
                    company_id or 'all_companies',
                    {
                        'consultados': consultados,
                        'aceptados': aceptados,
                        'rechazados': rechazados,
                        'errores': errores,
                        'mr_consultados': mr_res['consultados'],
                        'mr_aceptados': mr_res['aceptados'],
                        'mr_rechazados': mr_res['rechazados'],
                        'mr_errores': mr_res['errores'],
                    }
                )
        except Exception:
            pass

    return {
        'consultados': consultados,
        'aceptados': aceptados,
        'rechazados': rechazados,
        'pendientes': pendientes,
        'errores': errores,
        'detalles': detalles,
        'mr_consultados': mr_res['consultados'],
        'mr_aceptados': mr_res['aceptados'],
        'mr_rechazados': mr_res['rechazados'],
        'mr_pendientes': mr_res['pendientes'],
        'mr_errores': mr_res['errores'],
        'mr_detalles': mr_res['detalles'],
    }


def poll_pending_received_documents(company_id: str = None, limit: int = 50, db_path=None) -> dict:
    """
    Busca confirmaciones de compra (Mensaje Receptor en received_documents) en estados pendientes
    ('enviado', 'recibido_hacienda', 'en_proceso', 'procesando') y consulta su estado oficial ante Hacienda.
    """
    limit = max(1, min(int(limit or 50), 100))
    where = ["estado_hacienda IN ('enviado', 'recibido_hacienda', 'en_proceso', 'procesando')"]
    params = []

    if company_id:
        where.append("company_id = ?")
        params.append(str(company_id).strip())

    params.append(limit)
    sql = f"""
        SELECT id, company_id, consecutivo_receptor, clave_proveedor, estado_hacienda
        FROM received_documents
        WHERE {' AND '.join(where)}
        ORDER BY created_at ASC
        LIMIT ?
    """

    try:
        with database.get_db(db_path) as conn:
            rows = conn.execute(sql, params).fetchall()
    except Exception:
        return {
            'consultados': 0,
            'aceptados': 0,
            'rechazados': 0,
            'pendientes': 0,
            'errores': 0,
            'detalles': []
        }

    consultados = 0
    aceptados = 0
    rechazados = 0
    pendientes = 0
    errores = 0
    detalles = []

    for r in rows:
        rid = r['id']
        cid = r['company_id']
        consec_mr = r['consecutivo_receptor']
        consultados += 1

        try:
            rec_act = sync_received_document_status(cid, rid, actor='hacienda_poller', db_path=db_path)
            nuevo_est = rec_act.get('estado_hacienda')
            msg = rec_act.get('hacienda_mensaje', '')

            if nuevo_est == 'aceptado':
                aceptados += 1
            elif nuevo_est == 'rechazado':
                rechazados += 1
            else:
                pendientes += 1

            detalles.append({
                'id': rid,
                'company_id': cid,
                'consecutivo_receptor': consec_mr,
                'estado': nuevo_est,
                'mensaje': msg
            })
        except ReceptorError as e:
            errores += 1
            detalles.append({
                'id': rid,
                'company_id': cid,
                'consecutivo_receptor': consec_mr,
                'estado': 'error',
                'mensaje': str(e)
            })
        except Exception as e_unexp:
            errores += 1
            detalles.append({
                'id': rid,
                'company_id': cid,
                'consecutivo_receptor': consec_mr,
                'estado': 'error',
                'mensaje': f"Excepción en polling MR: {e_unexp}"
            })

    return {
        'consultados': consultados,
        'aceptados': aceptados,
        'rechazados': rechazados,
        'pendientes': pendientes,
        'errores': errores,
        'detalles': detalles
    }


def _poller_worker_loop(interval_seconds: int = 60, db_path=None):
    """Bucle del demonio en segundo plano."""
    logger.info(f"[HACIENDA POLLER] Iniciado con intervalo de {interval_seconds}s.")
    while not _poller_stop_event.is_set():
        try:
            res = poll_pending_hacienda_documents(limit=50, db_path=db_path)
            if res['consultados'] > 0 or res.get('mr_consultados', 0) > 0:
                logger.info(
                    f"[HACIENDA POLLER] Comprobantes procesados: {res['consultados']} "
                    f"(Aceptados: {res['aceptados']}, Rechazados: {res['rechazados']}, Pendientes: {res['pendientes']}) | "
                    f"MR procesados: {res.get('mr_consultados', 0)} "
                    f"(Aceptados: {res.get('mr_aceptados', 0)}, Rechazados: {res.get('mr_rechazados', 0)})"
                )
        except Exception as e:
            logger.warning(f"[HACIENDA POLLER] Error en ciclo de sincronización: {e}")

        # Dormir en incrementos cortos para responder rápido a stop()
        for _ in range(max(1, int(interval_seconds))):
            if _poller_stop_event.is_set():
                break
            time.sleep(1)

    logger.info("[HACIENDA POLLER] Demonio detenido limpiamente.")


def start_hacienda_poller(interval_seconds: int = 60, db_path=None):
    """Inicia el demonio en segundo plano si no está corriendo ya en este u otro worker."""
    global _poller_thread
    with _poller_lock:
        if _poller_thread and _poller_thread.is_alive():
            return False
        if not _acquire_poller_process_lock():
            logger.info("[HACIENDA POLLER] Otro worker ya tiene el lock del poller; omitiendo duplicado.")
            return False
        _poller_stop_event.clear()
        _poller_thread = threading.Thread(
            target=_poller_worker_loop,
            args=(interval_seconds, db_path),
            daemon=True,
            name="HaciendaPollerThread"
        )
        _poller_thread.start()
        return True


def stop_hacienda_poller():
    """Detiene el demonio en segundo plano y libera el lock entre procesos."""
    global _poller_thread
    with _poller_lock:
        _poller_stop_event.set()
        stopped = False
        if _poller_thread and _poller_thread.is_alive():
            _poller_thread.join(timeout=3)
            _poller_thread = None
            stopped = True
        _release_poller_process_lock()
        return stopped


def is_poller_running() -> bool:
    """Indica si el demonio en segundo plano está activo."""
    return bool(_poller_thread and _poller_thread.is_alive())
