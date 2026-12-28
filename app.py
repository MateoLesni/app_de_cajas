# app.py
from flask import Flask, g, redirect, url_for, request, render_template, flash, jsonify, session, Response, stream_with_context, send_from_directory
from flask_sqlalchemy import SQLAlchemy
from functools import wraps
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from apscheduler.schedulers.background import BackgroundScheduler
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
import glob
import atexit
import json
import subprocess
import shutil
import bcrypt
import os
import sys
import uuid
import time
import threading
import pickle
from itsdangerous import TimestampSigner
from datetime import datetime, timedelta
from werkzeug.utils import secure_filename
import pytz
import time
from collections import defaultdict
import psutil
import time
import platform
import concurrent.futures
from datetime import timedelta
import random

# Todo horario que la app genere o guarde es hora argentina (Cloud Run corre en UTC).
os.environ["TZ"] = "America/Argentina/Buenos_Aires"
if hasattr(time, "tzset"):
    time.tzset()

# Importar módulo de seguridad de tesorería
from modules.tesoreria_security import (
    init_security,
    csrf_protected,
    rate_limited,
    tesoreria_secured,
    CSRFProtection,
    AuditLogger
)

# ========================================================================
# ===== CONFIGURACIÓN INICIAL DE LA APLICACIÓN =====
# ========================================================================

# acá, declaro la app y ni bien declaro la app ya lo que hago es crear los decoradores
# .. y funciones necesarias, con el fin de que estén disponibles para los blueprints
# que importe luego y sea inyectable en los blueprints
# esto debe ser así ya que cargar el app.py está tardando mucho y no llega a cargar
# los decoradores antes de que los blueprints los necesiten

app = Flask(__name__)

from flask.json.provider import DefaultJSONProvider


class _JSONProviderAR(DefaultJSONProvider):
    # Flask serializa datetime como "Wed, 03 Dec 2026 17:20:53 GMT", pero los valores de la BD
    # ya son hora argentina: el navegador les restaba 3 horas. Se mandan como "YYYY-MM-DD HH:MM:SS".
    @staticmethod
    def default(o):
        if isinstance(o, datetime):
            if o.tzinfo is not None:
                o = o.astimezone(pytz.timezone("America/Argentina/Buenos_Aires")).replace(tzinfo=None)
            return o.strftime("%Y-%m-%d %H:%M:%S")
        return DefaultJSONProvider.default(o)


app.json = _JSONProviderAR(app)





@app.context_processor
def inject_role_level():
    try:
        lvl = get_user_level()
    except Exception:
        lvl = 1
    return {"role_level": int(lvl)}

import mysql.connector

def get_db_connection():
    db_name    = os.getenv("DB_NAME", "cajasdb")
    db_user    = os.getenv("DB_USER", "app_cajas")
    db_pass    = os.getenv("DB_PASS")
    db_charset = os.getenv("DB_CHARSET", "utf8mb4")
    db_tz      = os.getenv("DB_TIMEZONE", "America/Argentina/Buenos_Aires")
    db_host    = os.getenv("DB_HOST", "")      # puede ser '/cloudsql/PROJECT:REGION:INSTANCE'
    db_port    = int(os.getenv("DB_PORT", ""))

    if not db_pass:
        raise RuntimeError("DB_PASS no seteada")

    # kwargs comunes
    base_kwargs = dict(
        user=db_user,
        password=db_pass,
        database=db_name,
        autocommit=True,
        charset=db_charset,
        use_unicode=True,
    )

    # Si DB_HOST empieza con /cloudsql usamos Unix Socket (Cloud SQL)
    if db_host.startswith("/cloudsql/"):
        conn = mysql.connector.connect(
            unix_socket=db_host,
            **base_kwargs
        )
    else:
        # fallback a host:puerto (por ejemplo en local)
        conn = mysql.connector.connect(
            host=db_host or "127.0.0.1",
            port=db_port,
            **base_kwargs
        )

    # Setear zona horaria (opcional, si tu MySQL lo permite)
    try:
        with conn.cursor() as cur:
            cur.execute("SET time_zone = %s", (db_tz,))
    except Exception:
        pass

    return conn

def _normalize_fecha(fecha):
    if isinstance(fecha, datetime):
        return fecha.date()
    if isinstance(fecha, date):
        return fecha
    if isinstance(fecha, str):
        try:
            return datetime.strptime(fecha, "%Y-%m-%d").date()
        except ValueError:
            return None
    return None

def get_user_level() -> int:
    """
    Devuelve el nivel del rol desde sesión.
    Asume que guardaste 'role_level' en session en el login.
    Si no, mapeá role -> level acá.

    Niveles:
    1 = cajero
    2 = encargado/administrativo
    3 = auditor
    4 = anticipos (solo crea anticipos en locales asignados)
    5 = jefe_auditor
    6 = admin_anticipos (gestiona todos los anticipos)
    10 = soporte (reabrir cajas/locales, des-auditar, todo auditado)
    """
    lvl = session.get('role_level')
    if lvl is not None:
        return int(lvl)
    role = (session.get('role') or '').strip().lower()
    MAP = {
        'cajero': 1,
        'encargado': 2,
        'administrativo': 2,
        'auditor': 3,
        'anticipos': 4,  # Rol limitado: solo crea anticipos en locales asignados
        'jefe_auditor': 5,
        'admin_anticipos': 6,  # Rol especial: gestiona todos los anticipos
        'soporte': 10,  # Soporte Desarrollo: reabrir cajas/locales, des-auditar
    }
    return MAP.get(role, 0)

def get_user_allowed_locales() -> list:
    """
    Obtiene los locales a los que el usuario tiene acceso para anticipos.
    - Si el nivel es 6 (admin_anticipos), tiene acceso a TODOS los locales
    - Si el nivel es 4 (anticipos), consulta la tabla user_local_permissions
    - Caso contrario, retorna lista vacía (sin acceso a anticipos)
    """
    lvl = get_user_level()

    # Admin de anticipos (nivel 6) o soporte (nivel 10+): acceso total a todos los locales
    if lvl >= 6:
        return []  # Lista vacía significa "todos los locales"

    # Usuario con rol 'anticipos' (nivel 4): consultar permisos específicos
    if lvl == 4:
        username = session.get('username')
        if not username:
            return []

        try:
            conn = get_db_connection()
            cur = conn.cursor(dictionary=True)
            cur.execute("""
                SELECT local FROM user_local_permissions
                WHERE username = %s
                ORDER BY local ASC
            """, (username,))
            rows = cur.fetchall()
            cur.close()
            conn.close()
            return [row['local'] for row in rows]
        except Exception as e:
            print(f"⚠️  Error obteniendo permisos de locales: {e}")
            return []

    # Otros roles (cajero, encargado, auditor, jefe_auditor): sin acceso a anticipos
    return []

def can_user_access_local_for_anticipos(local: str) -> bool:
    """
    Verifica si el usuario actual puede acceder a un local específico para anticipos.
    - Si nivel == 6 (admin_anticipos): puede acceder a todos
    - Si nivel == 4 (anticipos): verifica en user_local_permissions
    - Otros niveles: False
    """
    lvl = get_user_level()

    # Admin de anticipos (nivel 6) o soporte (nivel 10+): acceso total
    if lvl >= 6:
        return True

    # Auditor (nivel 3): ve todos los locales; puede crear anticipos desde su vista
    if lvl == 3:
        return True

    # Usuario con rol 'anticipos' (nivel 4): verificar permiso específico
    if lvl == 4:
        allowed_locales = get_user_allowed_locales()
        return local in allowed_locales

    # Otros roles: sin acceso
    return False

def is_local_closed(conn, local:str, fecha) -> bool:
    cur = conn.cursor()
    cur.execute("""
        SELECT estado FROM cierres_locales
        WHERE local=%s AND fecha=%s
        LIMIT 1
    """, (local, _normalize_fecha(fecha)))
    row = cur.fetchone()
    cur.close()
    # Si no existe registro, lo consideramos abierto (estado=1)
    return (row is not None and int(row[0]) == 0)


def is_local_auditado(conn, local: str, fecha) -> bool:
    """
    Verifica si un local está marcado como auditado para una fecha específica.
    Retorna True si existe un registro en locales_auditados.
    """
    f = _normalize_fecha(fecha)
    if not f:
        return False

    cur = conn.cursor()
    try:
        cur.execute("""
            SELECT COUNT(*) FROM locales_auditados
            WHERE local=%s AND DATE(fecha)=%s
        """, (local, f))
        row = cur.fetchone()
        return row and row[0] > 0
    finally:
        cur.close()

MSG_LOCAL_ABIERTO = "El local está abierto: no se puede modificar información hasta que se cierre."


def can_edit(conn, local: str, caja: str, turno: str, fecha, user_level: int) -> bool:
    """
    Reglas:
    - Si el LOCAL está AUDITADO: NADIE puede modificar (ni siquiera nivel 3).
    - Si el LOCAL está cerrado (por día): sólo nivel 3 puede modificar.
    - Si el LOCAL está abierto:
        * Nivel 3 a 9 (auditor y afines) NO puede modificar: solo lectura hasta que se cierre.
        * Nivel 2 (y soporte 10+) puede modificar aunque la CAJA esté cerrada.
        * Nivel 1 sólo puede modificar con CAJA abierta (por turno).
    """
    f = _normalize_fecha(fecha)

    # Si está auditado, solo soporte (nivel 10+) puede editar
    if is_local_auditado(conn, local, f):
        return user_level >= 10

    # Cierre de local es global por fecha (ignora turno)
    if is_local_closed(conn, local, f):
        return user_level >= 3

    # Local abierto: el auditor (3 a 9) solo mira; soporte (10+) sí puede
    if 3 <= user_level < 10:
        try:
            g.motivo_no_edit = MSG_LOCAL_ABIERTO
        except RuntimeError:
            pass
        return False

    # Local abierto: L2 (y soporte) puede modificar aunque la caja esté cerrada
    if user_level >= 2:
        return True

    # L1: sólo si la caja (para ese turno) está abierta
    return is_caja_abierta(conn, local, caja, f, turno)


def can_edit_remesa_retirada(conn, local: str, caja: str, turno: str, fecha, user_level: int) -> bool:
    """
    Permisos especiales para editar 'retirada_por' y 'fecha_retirada' de remesas:
    - Nivel 3 (auditor/admin): Puede editar SIEMPRE (es solo informativo para flujo de dinero)
    - Nivel 2 (encargado): Puede editar SIEMPRE (es solo informativo para flujo de dinero)
    - Nivel 1 (cajero): Puede editar mientras local NO esté auditado (puede estar cerrado el local y/o la caja)
    """
    # Niveles 2 y 3 (encargado/admin/auditor): SIEMPRE pueden actualizar retirada, sin importar estado
    # Ya que es solo informativo para flujo de dinero, no afecta datos contables
    if user_level >= 2:
        return True

    f = _normalize_fecha(fecha)

    # Nivel 1 (cajero): solo puede editar si NO está auditado
    if is_local_auditado(conn, local, f):
        return False

    # Nivel 1: puede editar si no está auditado
    return True

# ==== RBAC Lectura/Escritura común ====
from flask import g, request, session, jsonify
from functools import wraps

# --- Subquery: "caja cerrada" (usa tu tabla de estado de cajas) ---
# Ajustado a: tablas "cajas_estado", columna fecha_operacion y estado=0 (cerrada).
CLOSED_BOX_SUBQUERY = """
  EXISTS (
    SELECT 1
    FROM cajas_estado cc
    WHERE cc.local COLLATE utf8mb4_unicode_ci = {a}.local COLLATE utf8mb4_unicode_ci
      AND cc.caja COLLATE utf8mb4_unicode_ci = {a}.caja COLLATE utf8mb4_unicode_ci
      AND LOWER(cc.turno) = LOWER({a}.turno)
      AND DATE(cc.fecha_operacion) = DATE({a}.fecha)
      AND cc.id = (
        SELECT MAX(cc2.id)
        FROM cajas_estado cc2
        WHERE cc2.local = cc.local
          AND cc2.caja  = cc.caja
          AND LOWER(cc2.turno) = LOWER(cc.turno)
          AND DATE(cc2.fecha_operacion) = DATE(cc.fecha_operacion)
      )
      AND cc.estado = 0  -- el ÚLTIMO estado del día/turno es "cerrada"
  )
"""


# --- Subquery: "local cerrado" (usa tu tabla de cierres de local) ---
# Ajustado a: tabla "cierres_locales", columna fecha y estado=0 (cerrado).
CLOSED_LOCAL_SUBQUERY = """
  EXISTS (
    SELECT 1
    FROM cierres_locales cl
    WHERE cl.local COLLATE utf8mb4_unicode_ci = {a}.local COLLATE utf8mb4_unicode_ci
      AND DATE(cl.fecha) = DATE({a}.fecha)
      AND cl.estado = 0  -- 0 = cerrado
  )
"""

# --- Subquery: "local auditado" (usa tabla locales_auditados) ---
AUDITED_LOCAL_SUBQUERY = """
  EXISTS (
    SELECT 1
    FROM locales_auditados la
    WHERE la.local = {a}.local
      AND DATE(la.fecha) = DATE({a}.fecha)
  )
"""

def _ctx_from_request():
    """Extrae contexto (local/caja/fecha/turno) desde args/JSON + session.local."""
    data = request.get_json(silent=True) or {}

    # Para auditores: priorizar local del request/body, sino usar get_local_param()
    # Para otros roles: usar get_local_param() que devuelve session['local']
    local_from_request = request.args.get('local') or data.get('local')
    if local_from_request:
        local_value = local_from_request
    else:
        local_value = get_local_param()

    return {
        'local': local_value,
        'caja':  request.args.get('caja')  or data.get('caja'),
        'fecha': request.args.get('fecha') or data.get('fecha'),
        'turno': request.args.get('turno') or data.get('turno'),
    }

def get_user_locales(user_id):
    """
    Obtiene todos los locales asignados a un usuario desde user_locales.

    Args:
        user_id: ID del usuario

    Returns:
        list: Lista de locales ['Local1', 'Local2', ...]
              Si no hay en user_locales, fallback a users.local
    """
    try:
        conn = get_db_connection()
        cur = conn.cursor(dictionary=True)  # FIX: Usar dictionary=True para devolver diccionarios

        # Intentar obtener de user_locales
        cur.execute("""
            SELECT local
            FROM user_locales
            WHERE user_id = %s
            ORDER BY local
        """, (user_id,))

        locales = [row['local'] for row in cur.fetchall()]

        # Si no hay en user_locales, fallback a users.local
        if not locales:
            cur.execute("SELECT local FROM users WHERE id = %s", (user_id,))
            user = cur.fetchone()
            if user and user.get('local'):
                locales = [user['local']]

        cur.close()
        conn.close()

        return locales
    except Exception as e:
        # FIX: Usar print en vez de logger que puede no estar definido
        print(f"❌ Error obteniendo locales del usuario {user_id}: {e}")
        # Fallback a session['local']
        return [session.get('local')] if session.get('local') else []

def get_local_param():
    """
    Obtiene el local según el nivel del usuario:
    - Nivel 3-4 (Auditor/Jefe): Usa request.args.get('local'), fallback a session
    - Nivel 2 (Encargado): Usa request.args.get('local') SI está en available_locales
    - Nivel 1 (Cajero): Solo session['local']
    """
    lvl = get_user_level()

    if lvl >= 3:
        # Auditor/Jefe: prioridad al parámetro, fallback a session
        local_param = (request.args.get('local') or '').strip()
        return local_param if local_param else session.get('local')

    elif lvl == 2:
        # NUEVO: Encargado puede seleccionar entre sus locales asignados
        local_param = (request.args.get('local') or '').strip()
        available = session.get('available_locales', [])

        # Si el parámetro está en la lista de locales permitidos, usarlo
        if local_param and local_param in available:
            return local_param

        # Sino, usar el local de sesión
        return session.get('local')

    else:
        # Cajero: solo su local de sesión
        return session.get('local')

def read_scope_sql(alias: str = 't') -> str:
    """
    Qué filas puede VER cada rol en endpoints de lectura (SELECT):
      - Nivel 1 (cajero) y 2 (encargado/administrativo): sin filtro extra → ven también
        las cajas abiertas (antes el encargado solo veia cajas cerradas; se saco a pedido
        operativo: ya podia EDITAR cajas abiertas pero no verlas). Solo afecta LECTURA:
        los permisos de escritura siguen en can_edit / require_edit_ctx, y el cierre de
        local sigue exigiendo todas las cajas cerradas.
      - Nivel 3+ (auditor): tambien sin filtro → ve los locales abiertos, pero no puede
        modificarlos hasta que se cierren (lo bloquea can_edit).
    (CLOSED_BOX_SUBQUERY y CLOSED_LOCAL_SUBQUERY quedan definidos por si hay que volver atras.)
    """
    return ""

def with_read_scope(alias='t'):
    """
    Decorador para endpoints GET:
      - Expone g.read_scope con el fragmento SQL de visibilidad según el rol.
    Uso:
      @app.route('/remesas_hoy')
      @login_required
      @with_read_scope('t')
      def remesas_hoy():
          sql = f\"\"\"SELECT ... FROM remesas_trns t WHERE ... {g.read_scope} ORDER BY ...\"\"\"
          ...
    """
    def deco(fn):
        @wraps(fn)
        def wrapper(*a, **k):
            g.read_scope = read_scope_sql(alias)
            return fn(*a, **k)
        return wrapper
    return deco

def require_edit_ctx(fn):
    """
    Decorador para endpoints de ESCRITURA (POST/PUT/DELETE):
      - Ensambla contexto (local, caja, fecha, turno)
      - Valida permiso con can_edit(...)
      - Si todo ok, expone g.ctx con el contexto validado.
    Uso:
      @app.route('/remesas/<int:id>', methods=['PUT'])
      @login_required
      @require_edit_ctx
      def update_remesa(id):
          # g.ctx['local'], g.ctx['caja'], g.ctx['fecha'], g.ctx['turno']
          ...
    """
    @wraps(fn)
    def wrapper(*a, **k):
        ctx = _ctx_from_request()
        if not all([ctx['local'], ctx['caja'], ctx['fecha'], ctx['turno']]):
            return jsonify(success=False, msg='falta local/caja/fecha/turno'), 400
        conn = get_db_connection()
        try:
            lvl = get_user_level()
            # Verificar primero si está auditado para mensaje más claro
            # Excepción: soporte (nivel 10+) puede editar locales auditados
            if is_local_auditado(conn, ctx['local'], ctx['fecha']) and lvl < 10:
                return jsonify(success=False, msg='❌ El local está AUDITADO para esta fecha. No se pueden realizar más modificaciones.'), 403
            ok = can_edit(conn, ctx['local'], ctx['caja'], ctx['turno'], ctx['fecha'], lvl)
            motivo = None
            if not ok:
                if lvl < 3 and is_local_closed(conn, ctx['local'], ctx['fecha']):
                    motivo = (f"🔒 El local {ctx['local']} está CERRADO para el {ctx['fecha']}. "
                              f"No se puede cargar ni modificar nada de esa fecha. Si es un error, pedile a un auditor que lo reabra.")
                elif lvl == 1:
                    motivo = f"🔒 La caja {ctx['caja']} ({ctx['turno']}) está CERRADA para el {ctx['fecha']}. Solo el encargado puede modificarla."
                elif lvl >= 3:
                    motivo = MSG_LOCAL_ABIERTO
        finally:
            conn.close()
        if not ok:
            # 409 = conflicto por estado/rol (no permitido)
            return jsonify(success=False, msg=motivo or 'No permitido para tu rol/estado'), 409
        g.ctx = ctx
        return fn(*a, **k)
    return wrapper

@app.after_request
def _mensaje_local_abierto(resp):
    # Si can_edit rechazo a un auditor por local abierto, el mensaje es siempre el mismo
    motivo = g.get('motivo_no_edit')
    if motivo and resp.status_code in (403, 409) and resp.is_json:
        cuerpo = resp.get_json(silent=True)
        if isinstance(cuerpo, dict):
            cuerpo['msg'] = motivo
            if 'error' in cuerpo:
                cuerpo['error'] = motivo
            resp.set_data(json.dumps(cuerpo, ensure_ascii=False))
    return resp


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not session.get('user_id'):
            # guarda next (ruta original) solo para GET HTML
            if request.method == 'GET' and request.accept_mimetypes.accept_html:
                return redirect(url_for('login', next=request.full_path))
            return jsonify(success=False, msg='Auth requerido'), 401

        # IMPORTANTE: Forzar redirección para usuarios de anticipos
        # Si el usuario tiene rol 'anticipos' (nivel 4) o 'admin_anticipos' (nivel 6)
        # y NO está accediendo a rutas permitidas, redirigir a /gestion-anticipos
        user_level = get_user_level()
        current_endpoint = request.endpoint

        # Rutas permitidas para usuarios de anticipos
        allowed_endpoints_anticipos = [
            'gestion_anticipos_page',
            'logout',
            'api_mi_perfil_anticipos',
            'listar_anticipos_recibidos',
            'crear_anticipo_recibido',
            'editar_anticipo_recibido',
            'api_anticipo_enviar_oppen',  # reintento de envio a Oppen (OnAccNr)
            'api_medio_anticipo_paymode',
            'api_medios_anticipos_paymodes',
            'api_anticipo_cambiar_medio',
            'files.view_item',
            'files.download_item',
            'files.upload',
            'eliminar_anticipo_recibido',
            'api_locales',
            'api_locales_options',
            'get_cajas_por_local',  # Endpoint para obtener cajas de un local
            'auditoria.auditoria_locales',  # Endpoint /api/locales en blueprint auditoria
            'files_upload',
            'files_list',
            'files_download',
            'bp_files.upload',
            'bp_files.list',
            'bp_files.download',
            'static',
            'gestion_usuarios',  # Solo para admin_anticipos (nivel 6)
            'api_usuarios_anticipos_listar',
            'api_usuarios_anticipos_crear',
            'api_usuarios_anticipos_asignar_local',
            'api_usuarios_anticipos_quitar_local',
            'api_usuarios_anticipos_resetear_password',
            # Endpoints de medios de pago para anticipos
            'api_medios_anticipos_listar',  # Solo admin_anticipos (nivel 6)
            'api_medios_anticipos_crear',   # Solo admin_anticipos (nivel 6)
            'api_medios_anticipos_eliminar', # Solo admin_anticipos (nivel 6)
            'api_medios_anticipos_activos',  # Todos los usuarios de anticipos
            # Endpoints de gestión de anticipos
            'obtener_adjunto_anticipo',  # Ver comprobantes de anticipos
            'eliminar_anticipo_recibido',  # Eliminar anticipos (nivel 4+)
            'api_registro_info',
        ]

        # Rutas permitidas para usuario de Reportería (rol 'reporteria', nivel 9)
        allowed_endpoints_reporteria = [
            'ventas_extras_page',
            'api_ventas_extras_listar',
            'api_ventas_extras_crear',
            'api_ventas_extras_editar',
            'api_ventas_extras_eliminar',
            'api_ventas_extras_locales',
            'api_ventas_extras_reportes_diarios',
            'logout',
            'static',
        ]

        # Si el rol es 'reporteria' y NO está en una ruta permitida, redirigir / 403
        user_role = (session.get('role') or '').lower()
        if user_role == 'reporteria' and current_endpoint not in allowed_endpoints_reporteria:
            is_api_request = (
                request.path.startswith('/api/') or
                request.headers.get('X-Requested-With') == 'XMLHttpRequest' or
                'application/json' in request.headers.get('Accept', '')
            )
            if not is_api_request and request.method == 'GET':
                return redirect(url_for('ventas_extras_page'))
            return jsonify(success=False, msg='No tenés acceso a esta sección'), 403

        # Rutas permitidas para usuario dueno_ribs (rol 'dueno_ribs', nivel 8)
        allowed_endpoints_dueno_ribs = [
            'dashboard_ribs_page',
            'api_dashboard_ribs_data',
            'api_dashboard_ribs_export',
            'api_dashboard_ribs_locales',
            'logout',
            'static',
        ]
        if user_role == 'dueno_ribs' and current_endpoint not in allowed_endpoints_dueno_ribs:
            is_api_request = (
                request.path.startswith('/api/') or
                request.headers.get('X-Requested-With') == 'XMLHttpRequest' or
                'application/json' in request.headers.get('Accept', '')
            )
            if not is_api_request and request.method == 'GET':
                return redirect(url_for('dashboard_ribs_page'))
            return jsonify(success=False, msg='No tenés acceso a esta sección'), 403

        # Rutas permitidas para los roles de reporteria de nivel 8 que usan /reporte-bk:
        # 'reporte_bk' (Luis, terminales BK) y 'gestion_ng' (Juan Cruz, todos los locales
        # menos los excluidos; sin reporte Qantara, con export de facturas).
        allowed_endpoints_reporte_bk = [
            'reporte_bk_page',
            'api_reporte_bk_locales',
            'api_reporte_bk_data',
            'api_reporte_bk_export',
            'api_reporte_bk_export_ventas',
            'api_reporte_bk_export_facturas',
            'api_reporte_bk_export_venta_fiscal',   # solo reporte_bk (el endpoint lo valida)
            'logout',
            'static',
        ]
        # Anticipos en solo lectura + descarga, para los usuarios de ANTICIPOS_EXPORT_USUARIOS
        allowed_endpoints_anticipos_lectura = [
            'gestion_anticipos_page',
            'api_mi_perfil_anticipos',
            'listar_anticipos_recibidos',
            'exportar_anticipos_recibidos',
            'api_medios_anticipos_activos',
            'api_locales',
            'auditoria.auditoria_locales',
            'files.view_item',
            'files.download_item',
            'api_registro_info',
        ]
        if (user_role in ('reporte_bk', 'gestion_ng')
                and current_endpoint not in allowed_endpoints_reporte_bk
                and not (current_endpoint in allowed_endpoints_anticipos_lectura and _puede_exportar_anticipos())):
            is_api_request = (
                request.path.startswith('/api/') or
                request.headers.get('X-Requested-With') == 'XMLHttpRequest' or
                'application/json' in request.headers.get('Accept', '')
            )
            if not is_api_request and request.method == 'GET':
                return redirect(url_for('reporte_bk_page'))
            return jsonify(success=False, msg='No tenés acceso a esta sección'), 403

        # Rutas permitidas para usuario reporte_fabric (gerente Fabric Sushi, nivel 8)
        allowed_endpoints_reporte_fabric = [
            'reporte_fabric_page',
            'api_reporte_fabric_data',
            'api_reporte_fabric_export',
            'logout',
            'static',
        ]
        if user_role == 'reporte_fabric' and current_endpoint not in allowed_endpoints_reporte_fabric:
            is_api_request = (
                request.path.startswith('/api/') or
                request.headers.get('X-Requested-With') == 'XMLHttpRequest' or
                'application/json' in request.headers.get('Accept', '')
            )
            if not is_api_request and request.method == 'GET':
                return redirect(url_for('reporte_fabric_page'))
            return jsonify(success=False, msg='No tenés acceso a esta sección'), 403

        # Si es usuario de anticipos (nivel 4 o 6) y NO está en una ruta permitida
        if user_level in [4, 6] and current_endpoint not in allowed_endpoints_anticipos:
            # DEBUG: Imprimir endpoint actual
            print(f"🚫 ACCESO DENEGADO - Endpoint: '{current_endpoint}', Path: {request.path}, Nivel: {user_level}")

            # Detectar si es una petición API (empieza con /api/ o es AJAX)
            is_api_request = (
                request.path.startswith('/api/') or
                request.path.startswith('/files/') or
                request.headers.get('X-Requested-With') == 'XMLHttpRequest' or
                'application/json' in request.headers.get('Accept', '')
            )

            # Solo redirigir si es una petición GET de HTML (no APIs)
            if not is_api_request and request.method == 'GET':
                return redirect(url_for('gestion_anticipos_page'))
            # Si es API, retornar error 403
            return jsonify(success=False, msg='No tenés acceso a esta sección'), 403

        return view(*args, **kwargs)
    return wrapped





def _is_safe_url(target: str) -> bool:
    """Evita open-redirects: sólo permite URLs relativas o del mismo host."""
    if not target:
        return False
    ref_url = urlparse(request.host_url)
    test_url = urlparse(urljoin(request.host_url, target))
    return (test_url.scheme in ("http", "https") and ref_url.netloc == test_url.netloc)

# ---------- Router por nivel ----------
def route_for_current_role() -> str:
    """
    Devuelve la URL destino según nivel:
      1 -> 'index'            => '/'
      2 -> 'encargado'        => '/encargado' (o el que tengas: p.ej. 'ventas_cargadas')
      3 -> 'auditor'          => '/auditor'
      4 -> 'anticipos'        => '/gestion-anticipos'
      5+ -> 'jefe_auditor'    => '/auditor'
      6+ -> 'admin_anticipos' => '/gestion-anticipos'
    """
    try:
        lvl = int(get_user_level())
    except Exception:
        lvl = 1

    if lvl >= 10:
        # Soporte Desarrollo
        return url_for('soporte_page')

    # Rol 'dueno_ribs' (nivel 8) siempre va a /dashboard-ribs
    if (session.get('role') or '').lower() == 'dueno_ribs':
        return url_for('dashboard_ribs_page')

    # Roles 'reporte_bk' y 'gestion_ng' (nivel 8) siempre van a /reporte-bk
    if (session.get('role') or '').lower() in ('reporte_bk', 'gestion_ng'):
        return url_for('reporte_bk_page')

    # Rol 'reporte_fabric' (nivel 8) siempre va a /reporte-fabric
    if (session.get('role') or '').lower() == 'reporte_fabric':
        return url_for('reporte_fabric_page')

    if lvl == 2:
        # Encargado
        return url_for('encargado')
    if lvl == 4:
        # Anticipos
        return url_for('gestion_anticipos_page')
    if lvl >= 7:
        # Tesorería (7) y Jefe de Tesorería (8+)
        return url_for('tesoreria_home_new')
    if lvl >= 6:
        # Admin de anticipos
        return url_for('gestion_anticipos_page')
    if lvl >= 3:
        # Auditor y jefe_auditor
        return url_for('auditor')
    return url_for('index')












@app.route('/home')
@app.route('/inicio')
@login_required
def go_home():
    """
    Atajo para entrar siempre al lugar correcto según el nivel.
    Útil como landing post-login.
    """
    return redirect(route_for_current_role())

def redirect_after_login():
    nxt = request.args.get('next') or (request.form.get('next') if hasattr(request, 'form') else None)
    lvl = get_user_level()

    # Soporte (nivel 10+) siempre va a /soporte
    if lvl >= 10:
        return redirect(url_for('soporte_page'))

    # Usuario con rol 'reporteria' (nivel 9) siempre va a /ventas-extras
    if (session.get('role') or '').lower() == 'reporteria':
        return redirect(url_for('ventas_extras_page'))

    # Usuario con rol 'dueno_ribs' (nivel 8) siempre va a /dashboard-ribs
    if (session.get('role') or '').lower() == 'dueno_ribs':
        return redirect(url_for('dashboard_ribs_page'))

    # Usuarios con rol 'reporte_bk' o 'gestion_ng' (nivel 8) siempre van a /reporte-bk
    if (session.get('role') or '').lower() in ('reporte_bk', 'gestion_ng'):
        return redirect(url_for('reporte_bk_page'))

    # Usuario con rol 'reporte_fabric' (nivel 8) siempre va a /reporte-fabric
    if (session.get('role') or '').lower() == 'reporte_fabric':
        return redirect(url_for('reporte_fabric_page'))

    # Usuario con rol 'tesoreria' (nivel 7+) siempre va a /tesoreria
    if lvl >= 7:
        return redirect(url_for('tesoreria_home_new'))

    # Usuario con rol 'anticipos' (nivel 4) siempre va a /gestion-anticipos
    if lvl == 4:
        return redirect(url_for('gestion_anticipos_page'))

    # Admin de anticipos (nivel 6) también va a /gestion-anticipos
    if lvl == 6:
        return redirect(url_for('gestion_anticipos_page'))

    if nxt and _is_safe_url(nxt):
        path_only = urlparse(nxt).path or '/'
        if lvl == 2 and path_only in ('/', url_for('index')):
            return redirect(url_for('encargado'))   # <-- endpoint real de encargado
        if lvl >= 3 and path_only in ('/', url_for('index')):
            return redirect(url_for('auditor'))
        return redirect(nxt)
    return redirect(route_for_current_role())



# Inyectamos también la URL "inicio" correcta en los templates
@app.context_processor
def inject_role_level_and_home():
    try:
        lvl = get_user_level()
    except Exception:
        lvl = 1
    try:
        home_url = route_for_current_role()
    except Exception:
        home_url = url_for('index')
    return {
        "role_level": int(lvl),
        "home_url": home_url,
    }










def page_access_required(slug):
    def decorator(view):
        @wraps(view)
        def wrapped(*args, **kwargs):
            pages = session.get('pages') or []
            if slug not in pages:
                return jsonify(success=False, msg=f"Sin acceso a {slug}"), 403
            return view(*args, **kwargs)
        return wrapped
    return decorator

def role_min_required(min_level:int):
    def decorator(view):
        @wraps(view)
        def wrapped(*args, **kwargs):
            lvl = int(session.get('role_level') or 0)
            if lvl < min_level:
                return jsonify(success=False, msg='Rol insuficiente'), 403
            return view(*args, **kwargs)
        return wrapped
    return decorator
# app.py
from modules import files_gcs

# ... acá definís login_required, get_db_connection, can_edit, get_user_level, _normalize_fecha ...

files_gcs.inject_dependencies(
    login_required=login_required,
    get_db_connection=get_db_connection,
    can_edit=can_edit,
    get_user_level=get_user_level,
    _normalize_fecha_fn=_normalize_fecha,
    get_local_param=get_local_param,
)

from modules.files_gcs import bp_files     # ← importa el blueprint
app.register_blueprint(bp_files, url_prefix="/files")
from modules.auditoria import auditoria_bp
app.register_blueprint(auditoria_bp)
from modules.terminales import terminales_bp
app.register_blueprint(terminales_bp)
from modules.tabla_auditoria import tabla_auditoria_bp, registrar_auditoria, obtener_registro_anterior
app.register_blueprint(tabla_auditoria_bp)
from modules.api_externa import api_externa_bp   # API de solo lectura por API key (otras apps)
app.register_blueprint(api_externa_bp)
from modules.apertura_ef import apertura_ef_bp
app.register_blueprint(apertura_ef_bp)


app.secret_key = '8V#n*aQHYUt@7MdGBY0wE8f'  # Cambiar en producción
app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///registros.db'
app.config['SESSION_COOKIE_SECURE'] = False  # Cambiar a True solo en producción con HTTPS
app.config['SESSION_COOKIE_HTTPONLY'] = True
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'  # Permite cookies en navegación normal
app.config['PERMANENT_SESSION_LIFETIME'] = timedelta(days=3)  # Aumentar a 3 días
app.config['DATA_FOLDER'] = 'c:\\Users\\PROPIETARIO\\Downloads\\01.Proyectos\\form-project\\data'
db = SQLAlchemy(app)
from dotenv import load_dotenv
load_dotenv()

# Inicializar sistema de seguridad de tesorería
init_security(app)



# ________________
# 
# 
# _________________________________________________________________________________ #


@app.route('/', endpoint='index')
@login_required
@page_access_required('index')
def nuevo_registro():
    lvl = get_user_level()
    if lvl == 2:
        return redirect(url_for('encargado'))   # <-- endpoint real de encargado
    if lvl >= 3:
        return redirect(url_for('auditor'))

    # Nivel 1: render normal
    local = session.get('local')
    conn = get_db_connection()
    cur = conn.cursor()

    cur.execute("SELECT cantidad_cajas FROM locales WHERE local = %s LIMIT 1", (local,))
    row = cur.fetchone()
    cantidad_cajas = row[0] if row else 1

    cur.execute("SELECT turnos FROM locales WHERE local = %s", (local,))
    turnos = [r[0] for r in cur.fetchall()] or ['UNI']

    cur.close(); conn.close()

    # Obtener fecha actual para limitar el datepicker
    today = datetime.now().strftime('%Y-%m-%d')

    return render_template('index.html', cantidad_cajas=cantidad_cajas, turnos=turnos, today=today)


@app.route('/encargado', endpoint='encargado')
@login_required
@role_min_required(2)  # o el slug que corresponda
def encargado():
    # Defensa por nivel (opcional, pero recomendado)
    if get_user_level() < 2:
        return redirect(route_for_current_role())

    # NUEVO: Si el usuario tiene múltiples locales y viene parámetro local, actualizar sesión
    local_param = request.args.get('local')
    available_locales = session.get('available_locales', [])

    print(f"DEBUG encargado(): local_param='{local_param}', available_locales={available_locales}")

    if local_param and local_param in available_locales:
        print(f"DEBUG: Actualizando sesion de '{session.get('local')}' a '{local_param}'")
        # Actualizar local en sesión
        session['local'] = local_param
        # Actualizar society según el nuevo local
        try:
            conn_temp = get_db_connection()
            cur_temp = conn_temp.cursor(dictionary=True)
            cur_temp.execute("SELECT society FROM locales WHERE local = %s LIMIT 1", (local_param,))
            local_info = cur_temp.fetchone()
            if local_info and local_info.get('society'):
                session['society'] = local_info['society']
                print(f"DEBUG: Society actualizada a '{local_info['society']}'")
            cur_temp.close()
            conn_temp.close()
        except Exception as e:
            print(f"DEBUG: Error actualizando society: {e}")

    local = session.get('local')
    print(f"DEBUG: Local final para cargar datos: '{local}'")

    # Default seguros si por algún motivo no hay local en sesión
    cantidad_cajas = 1
    turnos = ['UNI']

    try:
        conn = get_db_connection()
        cur = conn.cursor()

        # cantidad de cajas
        cur.execute("SELECT cantidad_cajas FROM locales WHERE local = %s LIMIT 1", (local,))
        row = cur.fetchone()
        if row and row[0]:
            cantidad_cajas = int(row[0])

        # turnos habilitados
        cur.execute("SELECT turnos FROM locales WHERE local = %s", (local,))
        rows = cur.fetchall()
        turnos = [r[0] for r in rows] or ['UNI']
        print(f"DEBUG encargado(): Turnos para '{local}': {turnos}")
        print(f"DEBUG encargado(): Cantidad de cajas para '{local}': {cantidad_cajas}")

        cur.close(); conn.close()
    except Exception as e:
        # En caso de fallo DB, mantenemos defaults para no romper la vista
        print(f"DEBUG encargado(): Error cargando datos: {e}")
        pass

    # IMPORTANTE: pasar las variables que la plantilla espera
    # Obtener fecha actual para limitar el datepicker
    today = datetime.now().strftime('%Y-%m-%d')

    print(f"DEBUG encargado(): Renderizando template con cantidad_cajas={cantidad_cajas}, turnos={turnos}")

    return render_template(
        'index_encargado.html',
        cantidad_cajas=cantidad_cajas,
        turnos=turnos,
        today=today
    )


@app.route('/auditor', endpoint='auditor')
@login_required
@role_min_required(3)  # o el slug que corresponda
def encargado():
    # Defensa por nivel (opcional, pero recomendado)
    if get_user_level() < 3:
        return redirect(route_for_current_role())

    local = session.get('local')

    # Default seguros si por algún motivo no hay local en sesión
    cantidad_cajas = 1
    turnos = ['UNI']

    try:
        conn = get_db_connection()
        cur = conn.cursor()

        # cantidad de cajas
        cur.execute("SELECT cantidad_cajas FROM locales WHERE local = %s LIMIT 1", (local,))
        row = cur.fetchone()
        if row and row[0]:
            cantidad_cajas = int(row[0])

        # turnos habilitados
        cur.execute("SELECT turnos FROM locales WHERE local = %s", (local,))
        rows = cur.fetchall()
        turnos = [r[0] for r in rows] or ['UNI']

        cur.close(); conn.close()
    except Exception:
        # En caso de fallo DB, mantenemos defaults para no romper la vista
        pass

    # IMPORTANTE: pasar las variables que la plantilla espera
    # Obtener fecha actual para limitar el datepicker
    today = datetime.now().strftime('%Y-%m-%d')
    nivel_usuario = get_user_level()

    return render_template(
        'index_auditor.html',
        cantidad_cajas=cantidad_cajas,
        turnos=turnos,
        today=today,
        nivel_usuario=nivel_usuario
    )

@app.route('/tesoreria')
@login_required
@role_min_required(7)  # Solo tesorería (nivel 7+)
def tesoreria_old_redirect():
    """
    Redirección de la ruta antigua /tesoreria a /tesoreria/home
    """
    return redirect(url_for('tesoreria_home_new'))


# __________________________________REMESAS__________________________________________#
# =========================== REMESAS (turno + usuario) ============================

# =========================== REMESAS (turno + usuario) ============================
# ===============================
# REMESAS – LECTURAS (GET)
# ===============================
# Quita cualquier @with_read_scope acá
@app.route('/remesas_no_retiradas')
@login_required
def remesas_no_retiradas():
    """
    UNIFICADO: Trae TODAS las remesas de la caja/fecha/turno actual
    (tanto retiradas como no retiradas)
    """
    caja   = request.args.get("caja")
    local  = get_local_param()
    fecha  = request.args.get("fecha")
    turno  = request.args.get("turno")

    # Requiere caja, local, fecha Y turno
    if not (caja and local and fecha and turno):
        return jsonify([])

    conn = get_db_connection()
    cur  = conn.cursor(dictionary=True)
    try:
        # Trae TODAS las remesas de esta caja/fecha/turno (incluye campos USD)
        sql = """
          SELECT t.id, t.caja, t.nro_remesa, t.precinto, t.monto, t.retirada, t.retirada_por, t.fecha, t.turno,
                 t.divisa, t.monto_usd, t.cotizacion_divisa, t.total_conversion
          FROM remesas_trns t
          WHERE t.caja=%s
            AND t.local=%s
            AND DATE(t.fecha)=%s
            AND LOWER(t.turno) = LOWER(%s)
          ORDER BY t.id ASC
        """
        cur.execute(sql, (caja, local, _normalize_fecha(fecha), turno))
        return jsonify(cur.fetchall())
    except Exception as e:
        print("❌ remesas_no_retiradas:", e)
        return jsonify([])
    finally:
        try: cur.close()
        except: ...
        conn.close()


@app.route('/remesas_hoy')
@login_required
@with_read_scope('t')
def remesas_hoy():
    """
    DEPRECADO: Ya no se usa, todo se unificó en /remesas_no_retiradas
    Se mantiene por compatibilidad
    """
    return jsonify([])


# ===============================
# REMESAS – ALTAS (POST)
# ===============================

@app.route('/guardar_remesas_lote', methods=['POST'])
@login_required
@require_edit_ctx  # valida can_edit con (local,caja,fecha,turno) del body + session
def remesas_guardar_lote():
    """
    Body:
    {
      "caja": "Caja 1",
      "fecha": "2025-07-21",
      "turno": "UNI",
      "remesas": [
        {
          "nro_remesa": "...",
          "precinto": "...",
          "monto": "12.345,67" | 12345.67,
          "retirada": "Sí"|"No",
          "retirada_por": "Nombre",
          "fecha_retirada": "YYYY-MM-DD",   # opcional
          "divisa": "ARS"|"USD",            # opcional (default ARS)
          "monto_usd": "123,45",            # opcional (solo si divisa=USD)
          "cotizacion_divisa": "1.234,56"   # opcional (solo si divisa=USD)
        }, ...
      ]
    }
    """
    data    = request.get_json() or {}
    remesas = data.get('remesas') or []
    if not remesas:
        return jsonify(success=False, msg="No se recibieron remesas."), 400

    ctx     = g.ctx   # ← lo armó require_edit_ctx
    local   = ctx['local']
    caja    = ctx['caja']
    fecha   = _normalize_fecha(ctx['fecha'])
    turno   = ctx['turno']
    usuario = session.get('username')

    conn = get_db_connection()
    cur  = conn.cursor()
    try:
        sql = """
          INSERT INTO remesas_trns
          (usuario, local, caja, turno, fecha, nro_remesa, precinto, monto, retirada, retirada_por, fecha_retirada,
           divisa, monto_usd, cotizacion_divisa, estado_contable, ult_mod, estado)
          VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'Local',NOW(),'revision')
        """
        inserted = 0
        for t in remesas:
            nro_remesa   = (t.get('nro_remesa') or "").strip()
            precinto     = (t.get('precinto') or "").strip()

            # ===== NUEVO: Leer divisa y campos USD =====
            divisa = (t.get('divisa') or 'ARS').strip().upper()

            # monto saneado (para ARS)
            monto_str = str(t.get('monto', '0')).replace('.', '').replace(',', '.')
            try:   monto = float(monto_str or 0)
            except: monto = 0.0

            # ===== NUEVO: Procesar campos USD =====
            monto_usd = None
            cotizacion_divisa = None

            if divisa == 'USD':
                # Sanear monto_usd
                monto_usd_str = str(t.get('monto_usd', '0')).replace('.', '').replace(',', '.')
                try:   monto_usd = float(monto_usd_str or 0)
                except: monto_usd = 0.0

                # Sanear cotizacion_divisa
                cotizacion_str = str(t.get('cotizacion_divisa', '0')).replace('.', '').replace(',', '.')
                try:   cotizacion_divisa = float(cotizacion_str or 0)
                except: cotizacion_divisa = 0.0

                # Validar que ambos campos estén presentes
                if not monto_usd or not cotizacion_divisa:
                    raise ValueError(f"Remesa '{nro_remesa}': para remesas USD, monto_usd y cotizacion_divisa son obligatorios")

            # Convertir retirada a numérico: 1 (retirada) o 0 (no retirada)
            retirada_raw = (t.get('retirada') or "No").strip()
            if retirada_raw in ('Sí', 'Si', 'sí', 'si', 'SI', 'SÍ', '1', 1, True):
                retirada = 1
            else:
                retirada = 0

            retirada_por = (t.get('retirada_por') or "").strip()

            # Validar: si retirada=1, retirada_por es obligatorio
            if retirada == 1 and not retirada_por:
                raise ValueError(f"Remesa '{nro_remesa}': cuando está marcada como retirada, es obligatorio indicar quién la retiró")

            f_ret        = t.get('fecha_retirada')
            fecha_ret    = _normalize_fecha(f_ret) if f_ret else None

            cur.execute(sql, (usuario, local, caja, turno, fecha,
                              nro_remesa, precinto, monto, retirada, retirada_por, fecha_ret,
                              divisa, monto_usd, cotizacion_divisa))
            inserted += cur.rowcount

        conn.commit()
        return jsonify(success=True, inserted=inserted, msg="Remesas guardadas correctamente.")
    except Exception as e:
        conn.rollback()
        print("❌ ERROR al guardar remesas:", e)
        return jsonify(success=False, msg=str(e)), 500
    finally:
        try: cur.close()
        except: ...
        conn.close()


# ===============================
# REMESAS – UPDATE puntuales
# ===============================

@app.route("/actualizar_retirada", methods=["POST"])
@login_required
def remesas_actualizar_retirada():
    """
    ⚠️ DEPRECADO: Este endpoint ya no se usa desde el frontend.
    Las remesas se marcan como retiradas desde la sección "Remesas No Retiradas"
    usando el endpoint /api/remesas-no-retiradas/<id>/marcar-retirada

    Se mantiene temporalmente por compatibilidad.

    Body: { "id": 123, "retirada": "Sí"|"No", "retirada_por": "...", "fecha_retirada": "YYYY-MM-DD" (opcional) }

    Permisos especiales: Este endpoint permite editar 'retirada_por' y 'fecha_retirada'
    incluso con caja cerrada para nivel 1 (cajero), siempre que el local esté abierto.
    """
    try:
        data = request.get_json() or {}
        print(f"📨 actualizar_retirada recibió: {data}")

        remesa_id        = data.get('id')
        nueva_retirada   = data.get('retirada')
        retirada_por     = (data.get('retirada_por') or '').strip()
        fecha_retirada_s = data.get('fecha_retirada')

        if not remesa_id:
            return jsonify(success=False, msg="Falta id"), 400

        # Validar nueva_retirada si se proporciona
        if nueva_retirada and nueva_retirada not in ('Sí', 'No'):
            return jsonify(success=False, msg=f"Valor de 'retirada' inválido: {nueva_retirada}"), 400

        conn = get_db_connection()
        cur  = conn.cursor(dictionary=True)

        cur.execute("SELECT id, local, caja, fecha, turno, retirada FROM remesas_trns WHERE id=%s", (remesa_id,))
        row = cur.fetchone()
        if not row:
            cur.close()
            conn.close()
            return jsonify(success=False, msg="No existe la remesa"), 404

        # Si no se proporciona nueva_retirada, usar la actual
        if not nueva_retirada:
            nueva_retirada = row['retirada']

        # Usar permisos especiales para editar campos de retirada
        lvl = get_user_level()
        f_norm = _normalize_fecha(row['fecha'])

        # Debug: verificar estados
        is_auditado = is_local_auditado(conn, row['local'], f_norm)
        is_cerrado = is_local_closed(conn, row['local'], f_norm)

        print(f"🔍 Verificando permisos: nivel={lvl}, auditado={is_auditado}, cerrado={is_cerrado}, local={row['local']}, fecha={f_norm}")

        if not can_edit_remesa_retirada(conn, row['local'], row['caja'], row['turno'], row['fecha'], lvl):
            msg = f"No permitido (nivel={lvl}, auditado={is_auditado}, cerrado={is_cerrado})"
            print(f"❌ Permisos rechazados: {msg}")
            cur.close()
            conn.close()
            return jsonify(success=False, msg=msg), 403

        fecha_retirada = _normalize_fecha(fecha_retirada_s) if fecha_retirada_s else None

        cur2 = conn.cursor()
        cur2.execute("""
            UPDATE remesas_trns
               SET retirada=%s,
                   retirada_por=%s,
                   fecha_retirada = COALESCE(%s, fecha_retirada),
                   ult_mod=NOW()
             WHERE id=%s
        """, (nueva_retirada, retirada_por, fecha_retirada, remesa_id))
        conn.commit()

        print(f"✅ Remesa {remesa_id} actualizada correctamente")

        cur.close()
        cur2.close()
        conn.close()
        return jsonify(success=True, updated=cur2.rowcount)

    except Exception as e:
        print(f"❌ ERROR actualizar_retirada: {e}")
        import traceback
        traceback.print_exc()
        try:
            conn.rollback()
            conn.close()
        except:
            pass
        return jsonify(success=False, msg=str(e)), 500


@app.route('/remesas/<int:remesa_id>', methods=['PUT'])
@login_required
def remesas_update(remesa_id):
    """
    Body (opcional por campo): { nro_remesa, precinto, monto, retirada, retirada_por, fecha_retirada }
    """
    data = request.get_json() or {}

    conn = get_db_connection()
    cur  = conn.cursor(dictionary=True)
    try:
        # 1. Obtener registro anterior para auditoría
        datos_anteriores = obtener_registro_anterior(conn, 'remesas_trns', remesa_id)

        # contexto real → para can_edit
        cur.execute("SELECT id, local, caja, fecha, turno, origen_anticipo_id FROM remesas_trns WHERE id=%s", (remesa_id,))
        row = cur.fetchone()
        if not row:
            return jsonify(success=False, msg="No existe la remesa"), 404

        if row.get('origen_anticipo_id'):
            return jsonify(success=False, msg="Esta remesa fue creada por un anticipo y no puede modificarse. Para cambiarla, edite o elimine el anticipo correspondiente."), 403

        if not can_edit(conn, row['local'], row['caja'], row['turno'], row['fecha'], get_user_level()):
            return jsonify(success=False, msg="No permitido (caja/local cerrados para tu rol)"), 409

        sets, params = [], []
        datos_nuevos = {}

        def add(col, val):
            sets.append(f"{col}=%s")
            params.append(val)
            datos_nuevos[col] = val

        if 'nro_remesa' in data:
            add("nro_remesa", (data.get('nro_remesa') or "").strip())
        if 'precinto' in data:
            add("precinto", (data.get('precinto') or "").strip())

        # ===== NUEVO: Soporte para campos USD =====
        if 'divisa' in data:
            divisa = (data.get('divisa') or 'ARS').strip().upper()
            add("divisa", divisa)

            if divisa == 'USD':
                # Si es USD, procesar campos USD
                if 'monto_usd' in data:
                    monto_usd_str = str(data.get('monto_usd', '0')).replace('.', '').replace(',', '.')
                    try:
                        monto_usd = float(monto_usd_str or 0)
                        add("monto_usd", monto_usd)
                    except:
                        return jsonify(success=False, msg="Monto USD inválido"), 400

                if 'cotizacion_divisa' in data:
                    cotizacion_str = str(data.get('cotizacion_divisa', '0')).replace('.', '').replace(',', '.')
                    try:
                        cotizacion = float(cotizacion_str or 0)
                        add("cotizacion_divisa", cotizacion)
                    except:
                        return jsonify(success=False, msg="Cotización inválida"), 400

                # El trigger calculará total_conversion automáticamente
        else:
            # Si no viene divisa pero viene monto, es una remesa ARS tradicional
            if 'monto' in data:
                m = str(data.get('monto', '0')).replace('.', '').replace(',', '.')
                try: add("monto", float(m or 0))
                except: return jsonify(success=False, msg="Monto inválido"), 400

        # Convertir retirada a numérico
        if 'retirada' in data:
            r_raw = data.get('retirada')
            if str(r_raw).strip() in ('Sí', 'Si', 'sí', 'si', 'SI', 'SÍ', '1', 1, True):
                r_numeric = 1
            elif str(r_raw).strip() in ('No', 'no', 'NO', '0', 0, False, ''):
                r_numeric = 0
            else:
                return jsonify(success=False, msg=f"retirada inválida: {r_raw}"), 400
            add("retirada", r_numeric)

        if 'retirada_por' in data:
            add("retirada_por", (data.get('retirada_por') or "").strip())
        if 'fecha_retirada' in data:
            f = data.get('fecha_retirada')
            add("fecha_retirada", _normalize_fecha(f) if f else None)

        # Validar: si se está marcando como retirada, debe tener retirada_por
        if 'retirada' in datos_nuevos and datos_nuevos['retirada'] == 1:
            # Obtener retirada_por del request o de la BD actual
            retirada_por_value = datos_nuevos.get('retirada_por')
            if not retirada_por_value:
                # Verificar si ya existe en BD
                cur.execute("SELECT retirada_por FROM remesas_trns WHERE id=%s", (remesa_id,))
                existing = cur.fetchone()
                retirada_por_value = existing.get('retirada_por') if existing else None

            if not retirada_por_value or not retirada_por_value.strip():
                return jsonify(success=False, msg="Cuando una remesa está marcada como retirada, es obligatorio indicar quién la retiró"), 400

        if not sets:
            return jsonify(success=False, msg="Sin cambios"), 400

        sets.append("ult_mod=NOW()")
        sql = f"UPDATE remesas_trns SET {', '.join(sets)} WHERE id=%s"
        params.append(remesa_id)

        cur2 = conn.cursor()
        cur2.execute(sql, tuple(params))
        conn.commit()

        # 2. Registrar auditoría
        registrar_auditoria(
            conn=conn,
            accion='UPDATE',
            tabla='remesas_trns',
            registro_id=remesa_id,
            datos_anteriores=datos_anteriores,
            datos_nuevos=datos_nuevos,
            contexto_override={'local': row['local'], 'caja': row['caja'], 'fecha_operacion': row['fecha'], 'turno': row['turno']}
        )

        return jsonify(success=True, updated=cur2.rowcount)
    except Exception as e:
        conn.rollback()
        print("❌ remesas_update:", e)
        return jsonify(success=False, msg=str(e)), 500
    finally:
        try: cur.close()
        except: ...
        conn.close()


@app.route('/remesas/<int:remesa_id>', methods=['DELETE'])
@login_required
def remesas_delete(remesa_id):
    """
    Eliminar remesa:
    - Nivel 1 (cajero): Puede eliminar solo si es su caja Y está abierta
    - Nivel 2 (encargado): Puede eliminar mientras local esté abierto
    - Nivel 3 (auditor): Puede eliminar mientras local NO esté auditado
    """
    lvl = get_user_level()

    conn = get_db_connection()
    cur  = conn.cursor(dictionary=True)
    try:
        # 1. Obtener registro anterior para auditoría
        datos_anteriores = obtener_registro_anterior(conn, 'remesas_trns', remesa_id)

        cur.execute("SELECT id, local, caja, fecha, turno, origen_anticipo_id FROM remesas_trns WHERE id=%s", (remesa_id,))
        row = cur.fetchone()
        if not row:
            cur.close()
            conn.close()
            return jsonify(success=False, msg="No existe la remesa"), 404

        if row.get('origen_anticipo_id'):
            cur.close()
            conn.close()
            return jsonify(success=False, msg="Esta remesa fue creada por un anticipo y no puede eliminarse. Para quitarla, elimine el anticipo correspondiente."), 403

        # Verificar permisos según nivel
        if not can_edit(conn, row['local'], row['caja'], row['turno'], row['fecha'], lvl):
            cur.close()
            conn.close()
            return jsonify(success=False, msg="No permitido (local cerrado/auditado para tu rol)"), 403

        cur2 = conn.cursor()
        cur2.execute("DELETE FROM remesas_trns WHERE id=%s", (remesa_id,))
        conn.commit()

        # 2. Registrar auditoría
        registrar_auditoria(
            conn=conn,
            accion='DELETE',
            tabla='remesas_trns',
            registro_id=remesa_id,
            datos_anteriores=datos_anteriores,
            contexto_override={'local': row['local'], 'caja': row['caja'], 'fecha_operacion': row['fecha'], 'turno': row['turno']}
        )

        cur.close()
        cur2.close()
        conn.close()
        return jsonify(success=True, deleted=cur2.rowcount)
    except Exception as e:
        conn.rollback()
        print("❌ remesas_delete:", e)
        try:
            cur.close()
            conn.close()
        except:
            pass
        return jsonify(success=False, msg=str(e)), 500


    # _________________________________________ tarjetas ____________________-
# =========================
#  TARJETAS (helpers + API)
# =========================
# ----------------------------------------------
# TARJETAS (con TURNO + USUARIO en todas las ops)
# ----------------------------------------------
import json
from flask import request, jsonify

def _parse_float(value):
    """
    Reemplazo seguro para json.loads(..., parse_float=_parse_float)
    Limpia comas y puntos según formato argentino antes de convertir.
    """
    try:
        if value is None or str(value).strip() == "":
            return 0.0
        s = str(value).strip()

        # Elimina espacios y símbolos monetarios
        s = s.replace("$", "").replace(" ", "")

        # Si tiene formato argentino (1.234,56) -> 1234.56
        if "," in s and "." in s and s.find(".") < s.find(","):
            s = s.replace(".", "").replace(",", ".")
        else:
            s = s.replace(",", ".")  # por si solo usa coma

        return float(s)
    except Exception:
        return 0.0

# Lista completa de tarjetas que siempre se deben insertar
TODAS_LAS_TARJETAS = [
    "VISA",
    "VISA DÉBITO",
    "VISA PREPAGO",
    "MASTERCARD",
    "MASTERCARD DÉBITO",
    "MASTERCARD PREPAGO",
    "CABAL",
    "CABAL DÉBITO",
    "AMEX",
    "MAESTRO",
    "NARANJA",
    "MAS DELIVERY",
    "DINERS",
    "PAGOS INMEDIATOS"
]

def _ensure_full_brand_set(conn, local, caja, turno, fecha, terminal, lote, usuario, tarjetas_cargadas):
    """
    Garantiza que TODAS las tarjetas del conjunto estándar existan para el lote.
    Si una tarjeta no vino en tarjetas_cargadas, se inserta con monto=0 y monto_tip=0.
    """
    cursor = conn.cursor()

    sql_upsert = """
        INSERT INTO tarjetas_trns
        (usuario, local, caja, turno, tarjeta, terminal, lote, monto, monto_tip, fecha, estado)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'revision')
        ON DUPLICATE KEY UPDATE
          usuario=VALUES(usuario),
          estado='revision'
    """

    # Crear set de tarjetas ya cargadas
    tarjetas_existentes = {t.upper() for t in tarjetas_cargadas}

    # Insertar las que faltan en 0
    for tarjeta in TODAS_LAS_TARJETAS:
        if tarjeta.upper() not in tarjetas_existentes:
            cursor.execute(sql_upsert, (
                usuario, local, caja, turno, tarjeta, terminal, lote, 0.0, 0.0, fecha
            ))

    cursor.close()


@app.route('/guardar_tarjetas_lote', methods=['POST'])
@login_required
@require_edit_ctx
def guardar_tarjetas_lote():
    data     = request.get_json() or {}
    tarjetas = data.get('tarjetas') or []
    # Descartar elementos que no sean dict (None, strings, etc.) para no romper
    # con "'NoneType' object has no attribute 'get'" si el front manda basura.
    tarjetas = [t for t in tarjetas if isinstance(t, dict)]
    if not tarjetas:
        return jsonify(success=False, msg="No se recibieron tarjetas"), 400

    ctx     = g.ctx
    local   = ctx['local']; caja = ctx['caja']; fecha = ctx['fecha']; turno = ctx['turno']
    usuario = session.get('username')

    # agrupamos por (terminal,lote) para luego completar el set de marcas
    grupos: Dict[Tuple[str,str], List[dict]] = {}
    for t in tarjetas:
        terminal = (t.get('terminal') or "").strip()
        lote     = (t.get('lote') or "").strip()
        if not terminal or not lote:
            # si falta, no procesamos esta fila
            continue
        grupos.setdefault((terminal, lote), []).append(t)

    try:
        conn = get_db_connection()
        cur  = conn.cursor(dictionary=True)

        # VALIDACIÓN: Verificar que ningún lote ya exista para este contexto
        for (terminal, lote) in grupos.keys():
            cur.execute("""
                SELECT COUNT(*) as cnt
                FROM tarjetas_trns
                WHERE local=%s AND caja=%s AND DATE(fecha)=%s AND turno=%s
                  AND terminal=%s AND lote=%s
            """, (local, caja, fecha, turno, terminal, lote))
            resultado = cur.fetchone()
            if resultado and resultado['cnt'] > 0:
                cur.close(); conn.close()
                return jsonify(
                    success=False,
                    msg=f"El lote '{lote}' para la terminal '{terminal}' ya existe en esta caja/fecha/turno. No se puede duplicar."
                ), 409

        # Si pasó la validación, procedemos con el insert
        sql_insert = """
            INSERT INTO tarjetas_trns
            (usuario, local, caja, turno, tarjeta, terminal, lote, monto, monto_tip, fecha, estado)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'revision')
        """

        inserted = 0
        for (terminal, lote), filas in grupos.items():
            tarjetas_cargadas = []

            # Primero: insert las que vinieron con datos
            for t in filas:
                tarjeta   = (t.get('tarjeta') or "").strip()
                if not tarjeta:
                    continue
                tarjetas_cargadas.append(tarjeta)
                monto     = _parse_float(t.get('monto', 0))
                monto_tip = _parse_float(t.get('tip', 0))
                cur.execute(sql_insert, (
                    usuario, local, caja, turno, tarjeta, terminal, lote, monto, monto_tip, fecha
                ))
                inserted += cur.rowcount

            # Luego: garantizar set completo de marcas con 0 (las que faltan)
            _ensure_full_brand_set(
                conn, local=local, caja=caja, turno=turno, fecha=fecha,
                terminal=terminal, lote=lote, usuario=usuario,
                tarjetas_cargadas=tarjetas_cargadas
            )

        conn.commit()
        cur.close(); conn.close()
        return jsonify(success=True, msg="Tarjetas guardadas correctamente.", inserted=inserted)
    except Exception as e:
        print("❌ ERROR al guardar tarjetas:", e)
        return jsonify(success=False, msg=f"Error al guardar tarjetas: {e}"), 500

# ------------------------------------------------------------------------------------
#  Listado de tarjetas cargadas del día (única tabla: incluye monto_tip)
#  Protegido por with_read_scope (L2/L3 ven según cierre de caja/local)
# ------------------------------------------------------------------------------------
@app.route("/tarjetas_cargadas_hoy")
@login_required
@with_read_scope('t')
def tarjetas_cargadas_hoy():
    caja      = request.args.get("caja")
    fecha_str = request.args.get("fecha")
    turno     = request.args.get("turno")
    local     = get_local_param()

    if not (caja and fecha_str and turno and local):
        return jsonify([])

    fecha = _normalize_fecha(fecha_str)
    if not fecha:
        return jsonify([])

    try:
        conn = get_db_connection()
        cursor = conn.cursor(dictionary=True)
        sql = f"""
            SELECT t.id, t.tarjeta, t.terminal, t.lote, t.monto, t.monto_tip, t.estado
              FROM tarjetas_trns t
             WHERE t.local=%s AND t.caja=%s AND DATE(t.fecha)=%s AND t.turno=%s
               {g.read_scope}
             ORDER BY t.terminal, t.lote, t.tarjeta, t.id
        """
        cursor.execute(sql, (local, caja, fecha, turno))
        resultados = cursor.fetchall()
        cursor.close(); conn.close()
        return jsonify(resultados)
    except Exception as e:
        print("❌ ERROR al consultar tarjetas cargadas:", e)
        return jsonify([])

# ------------------------------------------------------------------------------------
#  Update puntual de una tarjeta (monto y/o monto_tip)
#  can_edit por fila
# ------------------------------------------------------------------------------------
@app.route("/tarjetas/<int:tarjeta_id>", methods=["PUT"])
@login_required
def actualizar_tarjeta(tarjeta_id: int):
    data = request.get_json() or {}
    monto_raw   = data.get("monto")
    tip_raw     = data.get("monto_tip")
    estado_raw  = data.get("estado")  # opcional, por si luego querés marcar 'ok'/'cargado'

    try:
        conn = get_db_connection()
        cur  = conn.cursor(dictionary=True)

        # 1. Obtener registro anterior para auditoría
        datos_anteriores = obtener_registro_anterior(conn, 'tarjetas_trns', tarjeta_id)

        cur.execute("SELECT id, local, caja, fecha, turno FROM tarjetas_trns WHERE id=%s", (tarjeta_id,))
        row = cur.fetchone()
        if not row:
            cur.close(); conn.close()
            return jsonify(success=False, msg="Registro no encontrado"), 404

        if not can_edit(conn, row['local'], row['caja'], row['turno'], row['fecha'], get_user_level()):
            cur.close(); conn.close()
            return jsonify(success=False, msg="No permitido"), 409

        sets = []
        vals = []
        datos_nuevos = {}
        if monto_raw is not None:
            monto = _parse_float(monto_raw)
            sets.append("monto=%s"); vals.append(monto)
            datos_nuevos['monto'] = monto
        if tip_raw is not None:
            monto_tip = _parse_float(tip_raw)
            sets.append("monto_tip=%s"); vals.append(monto_tip)
            datos_nuevos['monto_tip'] = monto_tip
        if estado_raw is not None:
            sets.append("estado=%s"); vals.append(str(estado_raw))
            datos_nuevos['estado'] = str(estado_raw)

        if not sets:
            cur.close(); conn.close()
            return jsonify(success=False, msg="Sin cambios"), 400

        vals.append(tarjeta_id)
        cur2 = conn.cursor()
        cur2.execute(f"UPDATE tarjetas_trns SET {', '.join(sets)} WHERE id=%s", tuple(vals))
        conn.commit()

        # 2. Registrar auditoría
        registrar_auditoria(
            conn=conn,
            accion='UPDATE',
            tabla='tarjetas_trns',
            registro_id=tarjeta_id,
            datos_anteriores=datos_anteriores,
            datos_nuevos=datos_nuevos,
            contexto_override={'local': row['local'], 'caja': row['caja'], 'fecha_operacion': row['fecha'], 'turno': row['turno']}
        )

        cur2.close(); cur.close(); conn.close()
        return jsonify(success=True)
    except Exception as e:
        print("❌ ERROR al actualizar tarjeta:", e)
        return jsonify(success=False, msg=f"Error al actualizar tarjeta: {e}"), 500

# ------------------------------------------------------------------------------------
#  Delete en bloque por id (borra todo el grupo terminal/lote del día/turno/caja/local)
#  can_edit por fila
# ------------------------------------------------------------------------------------
@app.route("/tarjetas/<int:tarjeta_id>", methods=["DELETE"])
@login_required
def borrar_tarjeta(tarjeta_id: int):
    try:
        conn = get_db_connection()
        cur  = conn.cursor(dictionary=True)

        # 1. Obtener todos los registros del grupo para auditoría
        cur.execute("""
            SELECT id, local, caja, fecha, turno, terminal, lote
              FROM tarjetas_trns
             WHERE id=%s
        """, (tarjeta_id,))
        row = cur.fetchone()
        if not row:
            cur.close(); conn.close()
            return jsonify(success=False, msg="Registro no encontrado"), 404

        if not can_edit(conn, row['local'], row['caja'], row['turno'], row['fecha'], get_user_level()):
            cur.close(); conn.close()
            return jsonify(success=False, msg="No permitido"), 409

        # 2. Obtener todos los registros del lote que se van a eliminar
        cur.execute("""
            SELECT * FROM tarjetas_trns
             WHERE local=%s AND caja=%s AND DATE(fecha)=%s AND turno=%s
               AND terminal=%s AND lote=%s
        """, (row['local'], row['caja'], _normalize_fecha(row['fecha']), row['turno'], row['terminal'], row['lote']))
        registros_a_eliminar = cur.fetchall()

        cur2 = conn.cursor()
        cur2.execute("""
            DELETE FROM tarjetas_trns
             WHERE local=%s AND caja=%s AND DATE(fecha)=%s AND turno=%s
               AND terminal=%s AND lote=%s
        """, (row['local'], row['caja'], _normalize_fecha(row['fecha']), row['turno'], row['terminal'], row['lote']))
        eliminadas = cur2.rowcount
        conn.commit()

        # 3. Registrar auditoría para cada registro eliminado
        for reg in registros_a_eliminar:
            registrar_auditoria(
                conn=conn,
                accion='DELETE',
                tabla='tarjetas_trns',
                registro_id=reg['id'],
                datos_anteriores=dict(reg),
                descripcion=f"Eliminación de lote completo: {row['terminal']} / {row['lote']}",
                contexto_override={'local': row['local'], 'caja': row['caja'], 'fecha_operacion': row['fecha'], 'turno': row['turno']}
            )

        cur2.close(); cur.close(); conn.close()
        return jsonify(success=True, deleted=eliminadas)
    except Exception as e:
        print("❌ ERROR al borrar tarjetas (bloque):", e)
        return jsonify(success=False, msg=f"Error al borrar: {e}"), 500


# ------------------------------------------------------------------------------------
#  LOTES AUDITADOS - Solo para auditores (nivel 3)
# ------------------------------------------------------------------------------------
@app.route("/lotes_auditados", methods=["GET"])
@login_required
def obtener_lotes_auditados():
    """
    Obtiene los lotes auditados para una fecha/caja/turno/local específico.
    Query params: local, caja, fecha, turno
    """
    local = request.args.get("local")
    caja  = request.args.get("caja")
    fecha = request.args.get("fecha")
    turno = request.args.get("turno")

    if not all([local, caja, fecha, turno]):
        return jsonify(success=False, msg="Faltan parámetros"), 400

    try:
        conn = get_db_connection()
        cur = conn.cursor(dictionary=True)
        cur.execute("""
            SELECT terminal, lote, auditado, auditado_por, fecha_auditoria
            FROM lotes_auditados
            WHERE local=%s AND caja=%s AND DATE(fecha)=%s AND turno=%s
        """, (local, caja, fecha, turno))
        resultados = cur.fetchall()
        cur.close()
        conn.close()

        # Convertir a dict para fácil acceso desde JS
        lotes_dict = {}
        for r in resultados:
            key = f"{r['terminal']}||{r['lote']}"
            lotes_dict[key] = {
                'auditado': bool(r['auditado']),
                'auditado_por': r['auditado_por'],
                'fecha_auditoria': str(r['fecha_auditoria']) if r['fecha_auditoria'] else None
            }

        return jsonify(success=True, lotes=lotes_dict)
    except Exception as e:
        print("❌ ERROR al obtener lotes auditados:", e)
        return jsonify(success=False, msg=str(e)), 500


@app.route("/lotes_auditados/marcar", methods=["POST"])
@login_required
def marcar_lote_auditado():
    """
    Marca o desmarca un lote como auditado.
    Body: { local, caja, fecha, turno, terminal, lote, auditado: true/false }
    Solo para nivel 3 (auditores)
    """
    if get_user_level() < 3:
        return jsonify(success=False, msg="Solo auditores pueden marcar lotes"), 403

    data = request.get_json() or {}
    local    = data.get("local")
    caja     = data.get("caja")
    fecha    = data.get("fecha")
    turno    = data.get("turno")
    terminal = data.get("terminal")
    lote     = data.get("lote")
    auditado = data.get("auditado", True)
    usuario  = session.get("username")

    if not all([local, caja, fecha, turno, terminal, lote]):
        return jsonify(success=False, msg="Faltan parámetros"), 400

    try:
        conn = get_db_connection()
        cur = conn.cursor()

        if auditado:
            # Marcar como auditado
            cur.execute("""
                INSERT INTO lotes_auditados
                (local, caja, fecha, turno, terminal, lote, auditado, auditado_por, fecha_auditoria)
                VALUES (%s, %s, %s, %s, %s, %s, TRUE, %s, NOW())
                ON DUPLICATE KEY UPDATE
                  auditado=TRUE,
                  auditado_por=%s,
                  fecha_auditoria=NOW()
            """, (local, caja, fecha, turno, terminal, lote, usuario, usuario))
        else:
            # Desmarcar
            cur.execute("""
                INSERT INTO lotes_auditados
                (local, caja, fecha, turno, terminal, lote, auditado, auditado_por, fecha_auditoria)
                VALUES (%s, %s, %s, %s, %s, %s, FALSE, NULL, NULL)
                ON DUPLICATE KEY UPDATE
                  auditado=FALSE,
                  auditado_por=NULL,
                  fecha_auditoria=NULL
            """, (local, caja, fecha, turno, terminal, lote))

        conn.commit()
        cur.close()
        conn.close()
        return jsonify(success=True)
    except Exception as e:
        print("❌ ERROR al marcar lote auditado:", e)
        return jsonify(success=False, msg=str(e)), 500




    #____________________________________RAPPI_______________________________

# =================== R A P P I  (API con TURNOS) ===================
# ===== Rappi =====

@app.route('/guardar_rappi_lote', methods=['POST'])
@login_required
@require_edit_ctx  # usa local/caja/fecha/turno del body y valida can_edit
def guardar_rappi_lote():
    data = request.get_json() or {}
    transacciones = data.get('transacciones', []) or []

    if not transacciones:
        return jsonify(success=False, msg="No se recibieron transacciones"), 400

    # Contexto validado por el decorador
    ctx     = g.ctx
    local   = ctx['local']
    caja    = ctx['caja']
    fecha   = _normalize_fecha(ctx['fecha'])
    turno   = ctx['turno']
    usuario = session.get('username') or 'sistema'

    try:
        conn = get_db_connection()
        cur  = conn.cursor()

        sql = """
            INSERT INTO rappi_trns (usuario, caja, transaccion, monto, fecha, local, turno, estado)
            VALUES (%s, %s, %s, %s, %s, %s, %s, 'revision')
        """

        inserted = 0
        for t in transacciones:
            transaccion = (t.get('transaccion') or "").strip()
            m = t.get('monto', 0)
            try:
                if isinstance(m, str):
                    m = float(m.replace('.', '').replace(',', '.'))
                monto = float(m or 0)
            except Exception:
                monto = 0.0

            cur.execute(sql, (usuario, caja, transaccion, monto, fecha, local, turno))
            inserted += cur.rowcount

        conn.commit()
        cur.close(); conn.close()
        return jsonify(success=True, inserted=inserted, msg="Rappi guardado correctamente.")
    except Exception as e:
        print("❌ ERROR guardar_rappi_lote:", e)
        return jsonify(success=False, msg=str(e)), 500


# ===============================
# Rappi – LECTURA (GET)
# ===============================
@app.route('/rappi_cargadas')
@login_required
@with_read_scope('t')  # agrega g.read_scope acorde al nivel (L2: cajas cerradas; L3: locales cerrados)
def rappi_cargadas():
    local = get_local_param()
    caja  = request.args.get('caja')
    fecha = request.args.get('fecha')
    turno = request.args.get('turno')

    if not (local and caja and fecha and turno):
        return jsonify(success=True, datos=[])

    try:
        conn = get_db_connection()
        cur  = conn.cursor(dictionary=True)
        sql = f"""
            SELECT t.id, t.transaccion, t.monto, t.fecha, t.turno
              FROM rappi_trns t
             WHERE t.local=%s
               AND t.caja=%s
               AND t.turno=%s
               AND DATE(t.fecha)=%s
               {g.read_scope}   -- L2/L3 pueden ver aun con cierres
             ORDER BY t.id ASC
        """
        cur.execute(sql, (local, caja, turno, _normalize_fecha(fecha)))
        datos = cur.fetchall()
        cur.close(); conn.close()
        return jsonify(success=True, datos=datos)
    except Exception as e:
        print("❌ ERROR rappi_cargadas:", e)
        return jsonify(success=False, msg=str(e)), 500


# ===============================
# Rappi – UPDATE (PUT)
# ===============================
@app.route('/rappi/<int:rappi_id>', methods=['PUT'])
@login_required
def actualizar_rappi(rappi_id):
    data = request.get_json() or {}
    transaccion = (data.get('transaccion') or "").strip()

    try:
        imp = data.get('monto', 0)
        if isinstance(imp, str):
            imp = float(imp.replace('.', '').replace(',', '.'))
        importe = float(imp or 0)
    except Exception:
        return jsonify(success=False, msg="Monto inválido"), 400

    try:
        conn = get_db_connection()
        cur  = conn.cursor(dictionary=True)

        # 1. Obtener registro anterior para auditoría
        datos_anteriores = obtener_registro_anterior(conn, 'rappi_trns', rappi_id)

        cur.execute("SELECT id, local, caja, fecha, turno FROM rappi_trns WHERE id=%s", (rappi_id,))
        row = cur.fetchone()
        if not row:
            cur.close(); conn.close()
            return jsonify(success=False, msg="Registro no encontrado"), 404

        # Permisos por nivel/estado (L1/L2/L3)
        if not can_edit(conn, row['local'], row['caja'], row['turno'], row['fecha'], get_user_level()):
            cur.close(); conn.close()
            return jsonify(success=False, msg="No permitido (caja/local cerrados para tu rol)"), 409

        cur2 = conn.cursor()
        cur2.execute("""
            UPDATE rappi_trns
               SET transaccion=%s, monto=%s
             WHERE id=%s
        """, (transaccion, importe, rappi_id))
        conn.commit()

        # 2. Registrar auditoría
        registrar_auditoria(
            conn=conn,
            accion='UPDATE',
            tabla='rappi_trns',
            registro_id=rappi_id,
            datos_anteriores=datos_anteriores,
            datos_nuevos={'transaccion': transaccion, 'monto': importe},
            contexto_override={'local': row['local'], 'caja': row['caja'], 'fecha_operacion': row['fecha'], 'turno': row['turno']}
        )

        cur2.close(); cur.close(); conn.close()
        return jsonify(success=True)
    except Exception as e:
        print("❌ ERROR actualizar_rappi:", e)
        return jsonify(success=False, msg=str(e)), 500


# ===============================
# Rappi – DELETE
# ===============================
@app.route('/rappi/<int:rappi_id>', methods=['DELETE'])
@login_required
def borrar_rappi(rappi_id):
    try:
        conn = get_db_connection()
        cur  = conn.cursor(dictionary=True)

        # 1. Obtener registro anterior para auditoría
        datos_anteriores = obtener_registro_anterior(conn, 'rappi_trns', rappi_id)

        cur.execute("SELECT id, local, caja, fecha, turno FROM rappi_trns WHERE id=%s", (rappi_id,))
        row = cur.fetchone()
        if not row:
            cur.close(); conn.close()
            return jsonify(success=False, msg="Registro no encontrado"), 404

        if not can_edit(conn, row['local'], row['caja'], row['turno'], row['fecha'], get_user_level()):
            cur.close(); conn.close()
            return jsonify(success=False, msg="No permitido (caja/local cerrados para tu rol)"), 409

        cur2 = conn.cursor()
        cur2.execute("DELETE FROM rappi_trns WHERE id=%s", (rappi_id,))
        conn.commit()
        deleted = cur2.rowcount

        # 2. Registrar auditoría
        registrar_auditoria(
            conn=conn,
            accion='DELETE',
            tabla='rappi_trns',
            registro_id=rappi_id,
            datos_anteriores=datos_anteriores,
            contexto_override={'local': row['local'], 'caja': row['caja'], 'fecha_operacion': row['fecha'], 'turno': row['turno']}
        )

        cur2.close(); cur.close(); conn.close()
        return jsonify(success=True, deleted=deleted)
    except Exception as e:
        print("❌ ERROR borrar_rappi:", e)
        return jsonify(success=False, msg=str(e)), 500

## __________________________________ PEDIDOS YA _______________________________________
# ---------------------------
#  PEDIDOSYA (API)
# ---------------------------
# ---------------------------
#  PEDIDOSYA (API) con TURNO
# ---------------------------

# Usa tu _normalize_fecha ya definido en tu app.
# Aquí lo invocamos tal como lo tenés en otras secciones.

def is_caja_abierta_turno(conn, local, caja, fecha, turno="UNI"):
    """
    True si la caja/turno está ABIERTA para (local, caja, fecha, turno).
    Si no hay fila en cajas_estado => se considera ABIERTA (True).
    """
    turno = (turno or "UNI").upper()
    f = _normalize_fecha(fecha)
    cur = conn.cursor()
    try:
        cur.execute("""
            SELECT estado
              FROM cajas_estado
             WHERE local=%s AND caja=%s AND fecha_operacion=%s AND turno=%s
             LIMIT 1
        """, (local, caja, f, turno))
        row = cur.fetchone()
        # abierta si no hay fila o estado=1; cerrada si estado=0
        return (row is None) or (row[0] is None) or (int(row[0]) == 1)
    finally:
        cur.close()

# ===== PedidosYa =====
# Requiere utilidades ya presentes en tu app:
# - get_db_connection()
# - _normalize_fecha()
# - can_edit(conn, local, caja, turno, fecha, user_level) -> bool
# - get_user_level() -> int
# - require_edit_ctx: valida permisos de escritura y expone g.ctx = {local,caja,fecha,turno}
# - with_read_scope(alias): expone g.read_scope para filtrar según rol (L1/L2/L3)
# - login_required

# ===============================
# PedidosYa – CREAR (lote)
# ===============================
@app.route('/guardar_pedidosya_lote', methods=['POST'])
@login_required
@require_edit_ctx  # valida permisos y deja g.ctx con {local,caja,fecha,turno}
def guardar_pedidosya_lote():
    """
    Body:
    {
      "caja": "Caja 1",
      "fecha": "YYYY-MM-DD",
      "turno": "DIA" | "NOCHE" | "UNI",
      "transacciones": [{ "transaccion":"abc", "monto":"1.234,56" }, ...]
    }
    """
    data = request.get_json() or {}
    transacciones = data.get('transacciones', []) or []

    if not transacciones:
        return jsonify(success=False, msg="No se recibieron transacciones"), 400

    ctx     = g.ctx
    local   = ctx['local']
    caja    = ctx['caja']
    fecha   = _normalize_fecha(ctx['fecha'])
    turno   = (ctx['turno'] or 'UNI').upper()
    usuario = session.get('username') or 'sistema'

    try:
        conn = get_db_connection()
        cur  = conn.cursor()

        sql = """
            INSERT INTO pedidosya_trns (usuario, local, caja, turno, transaccion, monto, fecha, estado)
            VALUES (%s, %s, %s, %s, %s, %s, %s, 'revision')
        """

        inserted = 0
        for t in transacciones:
            transaccion = (t.get('transaccion') or "").strip()
            m = t.get('monto', 0)
            try:
                if isinstance(m, str):
                    m = float(m.replace('.', '').replace(',', '.'))
                monto = float(m or 0)
            except Exception:
                monto = 0.0

            cur.execute(sql, (usuario, local, caja, turno, transaccion, monto, fecha))
            inserted += cur.rowcount

        conn.commit()
        cur.close(); conn.close()
        return jsonify(success=True, inserted=inserted, msg="PedidosYa guardado correctamente.")
    except Exception as e:
        print("❌ ERROR guardar_pedidosya_lote:", e)
        return jsonify(success=False, msg=str(e)), 500


# ===============================
# PedidosYa – LECTURA (GET)
# ===============================
@app.route('/pedidosya_cargadas')
@login_required
@with_read_scope('t')  # agrega g.read_scope acorde a L1/L2/L3
def pedidosya_cargadas():
    """
    Query params: ?caja=Caja%201&fecha=YYYY-MM-DD&turno=DIA|NOCHE|UNI
    Respuesta: { success:true, datos:[{id, transaccion, monto, fecha, turno}, ...] }
    """
    local = get_local_param()
    caja  = request.args.get('caja')
    fecha = request.args.get('fecha')
    turno = (request.args.get('turno') or 'UNI').upper()

    if not (local and caja and fecha and turno):
        return jsonify(success=True, datos=[])

    try:
        conn = get_db_connection()
        cur  = conn.cursor(dictionary=True)
        sql = f"""
            SELECT t.id, t.transaccion, t.monto, t.fecha, t.turno
              FROM pedidosya_trns t
             WHERE t.local=%s
               AND t.caja=%s
               AND t.turno=%s
               AND DATE(t.fecha)=%s
               {g.read_scope}   -- L2/L3 pueden ver aun con cierres
             ORDER BY t.id ASC
        """
        cur.execute(sql, (local, caja, turno, _normalize_fecha(fecha)))
        datos = cur.fetchall()
        cur.close(); conn.close()
        return jsonify(success=True, datos=datos)
    except Exception as e:
        print("❌ ERROR pedidosya_cargadas:", e)
        return jsonify(success=False, msg=str(e)), 500


# ===============================
# PedidosYa – UPDATE (PUT)
# ===============================
@app.route('/pedidosya/<int:py_id>', methods=['PUT'])
@login_required
def actualizar_pedidosya(py_id):
    data = request.get_json() or {}
    transaccion = (data.get('transaccion') or "").strip()

    try:
        imp = data.get('monto', 0)
        if isinstance(imp, str):
            imp = float(imp.replace('.', '').replace(',', '.'))
        importe = float(imp or 0)
    except Exception:
        return jsonify(success=False, msg="Monto inválido"), 400

    try:
        conn = get_db_connection()
        cur  = conn.cursor(dictionary=True)

        # 1. Obtener registro anterior para auditoría
        datos_anteriores = obtener_registro_anterior(conn, 'pedidosya_trns', py_id)

        cur.execute("SELECT id, local, caja, fecha, turno FROM pedidosya_trns WHERE id=%s", (py_id,))
        row = cur.fetchone()
        if not row:
            cur.close(); conn.close()
            return jsonify(success=False, msg="Registro no encontrado"), 404

        # Permisos por nivel/estado (L1/L2/L3)
        if not can_edit(conn, row['local'], row['caja'], row['turno'], row['fecha'], get_user_level()):
            cur.close(); conn.close()
            return jsonify(success=False, msg="No permitido (caja/local cerrados para tu rol)"), 409

        cur2 = conn.cursor()
        cur2.execute("""
            UPDATE pedidosya_trns
               SET transaccion=%s, monto=%s
             WHERE id=%s
        """, (transaccion, importe, py_id))
        conn.commit()

        # 2. Registrar auditoría
        registrar_auditoria(
            conn=conn,
            accion='UPDATE',
            tabla='pedidosya_trns',
            registro_id=py_id,
            datos_anteriores=datos_anteriores,
            datos_nuevos={'transaccion': transaccion, 'monto': importe},
            contexto_override={'local': row['local'], 'caja': row['caja'], 'fecha_operacion': row['fecha'], 'turno': row['turno']}
        )

        cur2.close(); cur.close(); conn.close()
        return jsonify(success=True)
    except Exception as e:
        print("❌ ERROR actualizar_pedidosya:", e)
        return jsonify(success=False, msg=str(e)), 500


# ===============================
# PedidosYa – DELETE
# ===============================
@app.route('/pedidosya/<int:py_id>', methods=['DELETE'])
@login_required
def borrar_pedidosya(py_id):
    try:
        conn = get_db_connection()
        cur  = conn.cursor(dictionary=True)

        # 1. Obtener registro anterior para auditoría
        datos_anteriores = obtener_registro_anterior(conn, 'pedidosya_trns', py_id)

        cur.execute("SELECT id, local, caja, fecha, turno FROM pedidosya_trns WHERE id=%s", (py_id,))
        row = cur.fetchone()
        if not row:
            cur.close(); conn.close()
            return jsonify(success=False, msg="Registro no encontrado"), 404

        if not can_edit(conn, row['local'], row['caja'], row['turno'], row['fecha'], get_user_level()):
            cur.close(); conn.close()
            return jsonify(success=False, msg="No permitido (caja/local cerrados para tu rol)"), 409

        cur2 = conn.cursor()
        cur2.execute("DELETE FROM pedidosya_trns WHERE id=%s", (py_id,))
        conn.commit()
        deleted = cur2.rowcount

        # 2. Registrar auditoría
        registrar_auditoria(
            conn=conn,
            accion='DELETE',
            tabla='pedidosya_trns',
            registro_id=py_id,
            datos_anteriores=datos_anteriores,
            contexto_override={'local': row['local'], 'caja': row['caja'], 'fecha_operacion': row['fecha'], 'turno': row['turno']}
        )

        cur2.close(); cur.close(); conn.close()
        return jsonify(success=True, deleted=deleted)
    except Exception as e:
        print("❌ ERROR borrar_pedidosya:", e)
        return jsonify(success=False, msg=str(e)), 500


# _________________________________________ MERCADO PAGO _____________________________________
# ---------- MERCADO PAGO ----------


# --- Helpers si hiciera falta (si ya existen globales, podés omitirlos) ---
def _normalize_fecha(fecha):
    if isinstance(fecha, datetime):
        return fecha.date()
    if isinstance(fecha, date):
        return fecha
    if isinstance(fecha, str):
        try:
            return datetime.strptime(fecha, "%Y-%m-%d").date()
        except ValueError:
            return None
    return None

# Versión con TURNO (si ya tenés una global, usá esa):
# def is_caja_abierta(conn, local, caja, fecha, turno):
#     fecha = _normalize_fecha(fecha)
#     cur = conn.cursor()
#     cur.execute("""
#         SELECT estado FROM cajas_estado
#          WHERE local=%s AND caja=%s AND fecha_operacion=%s AND turno=%s
#     """, (local, caja, fecha, turno))
#     row = cur.fetchone()
#     cur.close()
#     return (row is None) or (row[0] is None) or (int(row[0]) == 1)

# --------------------------------------------------------------------
# Guardar lote (con TURNO + USUARIO)
# --------------------------------------------------------------------
# MERCADO PAGO (con rol/estado unificado como en REMESAS)
# --------------------------------------------------------------------
# ===============================
# MERCADOPAGO – ALTAS (POST)
# ===============================
@app.route('/guardar_mercadopago_lote', methods=['POST'])
@login_required
@require_edit_ctx  # valida can_edit con (local,caja,fecha,turno) del body + session
def guardar_mercadopago_lote():
    data      = request.get_json() or {}
    registros = data.get('registros', [])

    if not registros:
        return jsonify(success=False, msg="No se recibieron registros"), 400

    ctx     = g.ctx
    local   = ctx['local']
    caja    = ctx['caja']
    fecha   = _normalize_fecha(ctx['fecha'])
    turno   = ctx['turno']
    usuario = session.get('username')

    try:
        conn = get_db_connection()
        cur  = conn.cursor()
        sql = """
            INSERT INTO mercadopago_trns
                (usuario, local, caja, turno, tipo, terminal, comprobante, importe, fecha, estado)
            VALUES
                (%s, %s, %s, %s, %s, %s, %s, %s, %s,'revision')
        """
        inserted = 0
        for r in registros:
            tipo = (r.get("tipo") or "").upper()
            if tipo not in ("NORMAL", "TIP"):
                tipo = "NORMAL"

            terminal    = (r.get("terminal") or "").strip()
            comprobante = (r.get("comprobante") or "").strip()

            imp = r.get("importe", 0)
            try:
                if isinstance(imp, str):
                    imp = float((imp or "0").replace(".", "").replace(",", "."))
                importe = float(imp or 0)
            except Exception:
                importe = 0.0

            cur.execute(sql, (usuario, local, caja, turno, tipo, terminal, comprobante, importe, fecha))
            inserted += cur.rowcount

        conn.commit()
        cur.close(); conn.close()
        return jsonify(success=True, inserted=inserted, msg="MercadoPago guardado correctamente.")
    except Exception as e:
        print("❌ ERROR guardar_mercadopago_lote:", e)
        return jsonify(success=False, msg=str(e)), 500

# (Si preferís sin require_edit_ctx, tu versión original funciona.
#  Bastaría con reemplazar el decorador por @login_required y dejar el can_edit inline.)

# ===============================
# MERCADOPAGO – LECTURA (GET)
# ===============================
@app.route('/mercadopago_cargadas')
@login_required
@with_read_scope('t')
def mercado_pago_cargadas():
    caja  = request.args.get('caja')
    fecha = request.args.get('fecha')
    turno = request.args.get('turno')
    local = get_local_param()

    if not (caja and fecha and turno and local):
        return jsonify(success=True, datos=[])

    try:
        conn = get_db_connection()
        cur  = conn.cursor(dictionary=True)
        sql = f"""
            SELECT t.id, t.tipo, t.terminal, t.comprobante, t.importe, t.fecha, t.turno
              FROM mercadopago_trns t
             WHERE t.local=%s
               AND t.caja=%s
               AND t.turno=%s
               AND DATE(t.fecha)=%s
               {g.read_scope}   -- L2: cajas cerradas; L3: locales cerrados
             ORDER BY t.id ASC
        """
        cur.execute(sql, (local, caja, turno, _normalize_fecha(fecha)))
        datos = cur.fetchall()
        cur.close(); conn.close()
        return jsonify(success=True, datos=datos)
    except Exception as e:
        print("❌ ERROR mercado_pago_cargadas:", e)
        return jsonify(success=False, msg=str(e)), 500

# ===============================
# MERCADOPAGO – UPDATE (PUT)
# ===============================
@app.route('/mercadopago/<int:mp_id>', methods=['PUT'])
@login_required
def actualizar_mercadopago(mp_id):
    data = request.get_json() or {}

    tipo = (data.get('tipo') or '').upper()
    if tipo not in ('NORMAL', 'TIP'):
        tipo = 'NORMAL'
    terminal    = (data.get('terminal') or '').strip()
    comprobante = (data.get('comprobante') or '').strip()

    try:
        imp = data.get('importe')
        if isinstance(imp, str):
            imp = float(imp.replace('.', '').replace(',', '.'))
        importe = float(imp)
    except Exception:
        return jsonify(success=False, msg="Importe inválido"), 400

    try:
        conn = get_db_connection()
        cur  = conn.cursor(dictionary=True)
        cur.execute("SELECT id, local, caja, fecha, turno FROM mercadopago_trns WHERE id=%s", (mp_id,))
        row = cur.fetchone()
        if not row:
            cur.close(); conn.close()
            return jsonify(success=False, msg="Registro no encontrado"), 404

        # Permiso por rol/estado (igual que Remesas)
        if not can_edit(conn, row['local'], row['caja'], row['turno'], row['fecha'], get_user_level()):
            cur.close(); conn.close()
            return jsonify(success=False, msg="No permitido (caja/local cerrados para tu rol)"), 409

        # 1. Obtener registro anterior para auditoría
        datos_anteriores = obtener_registro_anterior(conn, 'mercadopago_trns', mp_id)

        cur2 = conn.cursor()
        cur2.execute("""
            UPDATE mercadopago_trns
               SET tipo=%s, terminal=%s, comprobante=%s, importe=%s
             WHERE id=%s
        """, (tipo, terminal, comprobante, importe, mp_id))
        conn.commit()

        # 2. Registrar auditoría
        datos_nuevos = {
            'tipo': tipo,
            'terminal': terminal,
            'comprobante': comprobante,
            'importe': importe
        }
        registrar_auditoria(
            conn=conn,
            accion='UPDATE',
            tabla='mercadopago_trns',
            registro_id=mp_id,
            datos_anteriores=datos_anteriores,
            datos_nuevos=datos_nuevos,
            contexto_override={
                'local': row['local'],
                'caja': row['caja'],
                'fecha_operacion': row['fecha'],
                'turno': row['turno']
            }
        )

        cur2.close(); cur.close(); conn.close()
        return jsonify(success=True)
    except Exception as e:
        print("❌ ERROR actualizar_mercadopago:", e)
        return jsonify(success=False, msg=str(e)), 500

# ===============================
# MERCADOPAGO – DELETE
# ===============================
@app.route('/mercadopago/<int:mp_id>', methods=['DELETE'])
@login_required
def borrar_mercadopago(mp_id):
    try:
        conn = get_db_connection()
        cur  = conn.cursor(dictionary=True)
        cur.execute("SELECT id, local, caja, fecha, turno FROM mercadopago_trns WHERE id=%s", (mp_id,))
        row = cur.fetchone()
        if not row:
            cur.close(); conn.close()
            return jsonify(success=False, msg="Registro no encontrado"), 404

        if not can_edit(conn, row['local'], row['caja'], row['turno'], row['fecha'], get_user_level()):
            cur.close(); conn.close()
            return jsonify(success=False, msg="No permitido (caja/local cerrados para tu rol)"), 409

        # 1. Obtener registro anterior para auditoría
        datos_anteriores = obtener_registro_anterior(conn, 'mercadopago_trns', mp_id)

        cur2 = conn.cursor()
        cur2.execute("DELETE FROM mercadopago_trns WHERE id=%s", (mp_id,))
        conn.commit()
        deleted = cur2.rowcount

        # 2. Registrar auditoría
        registrar_auditoria(
            conn=conn,
            accion='DELETE',
            tabla='mercadopago_trns',
            registro_id=mp_id,
            datos_anteriores=datos_anteriores,
            descripcion=f"Eliminación de MercadoPago: {datos_anteriores.get('terminal', '')} / {datos_anteriores.get('comprobante', '')}",
            contexto_override={
                'local': row['local'],
                'caja': row['caja'],
                'fecha_operacion': row['fecha'],
                'turno': row['turno']
            }
        )

        cur2.close(); cur.close(); conn.close()
        return jsonify(success=True, deleted=deleted)
    except Exception as e:
        print("❌ ERROR borrar_mercadopago:", e)
        return jsonify(success=False, msg=str(e)), 500

# ______________________________________ VENTAS (BASE + Z) ____________________________________________
# Reemplaza tu sección de "index" por esto.
# Quita: /guardar_ventas y TODOS los /ventas_especiales_*



# ===============================
# ANTICIPOS CONSUMIDOS
# ===============================

# ===============================
# Anticipos – CREATE (POST)
# ===============================
@app.route('/guardar_anticipos_lote', methods=['POST'])
@login_required
@require_edit_ctx  # usa local/caja/fecha/turno del body y valida can_edit
def guardar_anticipos_lote():
    """
    DEPRECADO: Endpoint viejo para guardar anticipos.
    El nuevo sistema usa /api/anticipos/consumir

    Retorna error para evitar uso del sistema antiguo.
    """
    return jsonify(
        success=False,
        msg="Este endpoint está deprecado. Use el nuevo sistema de anticipos en /api/anticipos/consumir"
    ), 410  # 410 Gone - recurso ya no disponible


# ===============================
# Anticipos – READ (GET) - DEPRECADO
# ===============================
@app.route('/anticipos_cargados')
@login_required
@with_read_scope('t')  # agrega g.read_scope acorde al nivel (L2: cajas cerradas; L3: locales cerrados)
def anticipos_cargados():
    """
    DEPRECADO: Este endpoint es para compatibilidad con el sistema antiguo.
    El nuevo sistema usa /api/anticipos/consumidos_en_caja
    Retorna datos vacíos para evitar errores.
    """
    # Retornar vacío - el nuevo sistema de anticipos_v2.js no usa este endpoint
    return jsonify(success=True, datos=[])


# ===============================
# Anticipos – UPDATE (PUT) - DEPRECADO
# ===============================
@app.route('/anticipos/<int:anticipo_id>', methods=['PUT'])
@login_required
def actualizar_anticipo(anticipo_id):
    """
    DEPRECADO: Endpoint viejo para actualizar anticipos.
    El nuevo sistema usa /api/anticipos_recibidos/editar/<id>
    """
    return jsonify(
        success=False,
        msg="Este endpoint está deprecado. Use /api/anticipos_recibidos/editar/<id>"
    ), 410  # 410 Gone


# ===============================
# Anticipos – DELETE - DEPRECADO
# ===============================
@app.route('/anticipos/<int:anticipo_id>', methods=['DELETE'])
@login_required
def borrar_anticipo(anticipo_id):
    """
    DEPRECADO: Endpoint viejo para eliminar anticipos.
    El nuevo sistema usa /api/anticipos_recibidos/eliminar/<id> o /api/anticipos/eliminar_de_caja
    """
    return jsonify(
        success=False,
        msg="Este endpoint está deprecado. Use /api/anticipos_recibidos/eliminar/<id> o /api/anticipos/eliminar_de_caja"
    ), 410  # 410 Gone


# ═══════════════════════════════════════════════════════════════════
# NUEVO SISTEMA DE ANTICIPOS RECIBIDOS
# ═══════════════════════════════════════════════════════════════════
# Parte 1: Creación y gestión de anticipos recibidos (admin_anticipos)
# Parte 2: Consumo de anticipos en cajas (cajeros)
# ═══════════════════════════════════════════════════════════════════

# ───────────────────────────────────────────────────────────────────
# PARTE 1: GESTIÓN DE ANTICIPOS RECIBIDOS (admin_anticipos)
# ───────────────────────────────────────────────────────────────────

@app.route('/api/locales/<local>/cajas', methods=['GET'])
@login_required
def get_cajas_por_local(local):
    """
    Obtiene las cajas disponibles para un local específico.
    Usa LIMIT 1 para evitar duplicados por turnos múltiples.

    Accesible para usuarios nivel 4+ (anticipos y admin_anticipos)

    Returns:
        JSON con array de nombres de cajas
    """
    user_level = get_user_level()
    if user_level < 4:
        return jsonify(success=False, msg="No tenés permisos para acceder a esta información"), 403

    try:
        conn = get_db_connection()
        cur = conn.cursor()

        # Obtener cantidad de cajas y turnos del local
        cur.execute("""
            SELECT cantidad_cajas, turnos
            FROM locales
            WHERE local = %s
        """, (local,))

        results = cur.fetchall()
        cur.close()
        conn.close()

        if not results:
            return jsonify(success=False, msg="Local no encontrado"), 404

        # Convertir cantidad_cajas a entero de forma segura (usar primera fila)
        cantidad_cajas = 0
        if results[0][0] is not None:
            try:
                cantidad_cajas = int(results[0][0])
            except (ValueError, TypeError):
                cantidad_cajas = 0

        # Generar array de cajas según la cantidad
        cajas = []
        for i in range(1, cantidad_cajas + 1):
            cajas.append(f"Caja {i}")

        # Obtener turnos únicos (puede haber múltiples filas para el mismo local)
        turnos = []
        for row in results:
            turno = row[1]  # Columna 'turnos'
            if turno and turno not in turnos:
                turnos.append(turno)

        # Determinar si tiene múltiples turnos
        tiene_multiples_turnos = len(turnos) > 1

        return jsonify(
            success=True,
            cajas=cajas,
            turnos=turnos,
            tiene_multiples_turnos=tiene_multiples_turnos
        )

    except Exception as e:
        print(f"[ERROR] get_cajas_por_local: {e}")
        return jsonify(success=False, msg="Error al obtener cajas del local"), 500

@app.route('/api/anticipos_recibidos/crear', methods=['POST'])
@login_required
def crear_anticipo_recibido():
    """
    Crear un nuevo anticipo recibido.
    Accesible para:
    - admin_anticipos (nivel 6): puede crear en cualquier local
    - anticipos (nivel 4): solo puede crear en los locales asignados

    Body:
    {
        "fecha_pago": "2025-12-01",
        "fecha_evento": "2025-12-15",
        "importe": 5000.00,
        "cliente": "Juan Pérez",
        "numero_transaccion": "TRX123456",
        "medio_pago": "Transferencia",
        "observaciones": "Reserva para evento...",
        "local": "Ribs Infanta"
    }
    """
    user_level = get_user_level()
    # Nivel 3 (auditor) tambien puede crear anticipos desde su vista
    if user_level < 3:
        return jsonify(success=False, msg="No tenés permisos para crear anticipos recibidos"), 403

    data = request.get_json() or {}

    # Validar campos requeridos
    required_fields = ['fecha_pago', 'fecha_evento', 'importe', 'cliente', 'local']
    for field in required_fields:
        if not data.get(field):
            return jsonify(success=False, msg=f"Campo requerido faltante: {field}"), 400

    try:
        from decimal import Decimal, InvalidOperation

        # Parsear y validar datos
        fecha_pago = _normalize_fecha(data['fecha_pago'])
        fecha_evento = _normalize_fecha(data['fecha_evento'])

        # Usar Decimal para evitar pérdida de precisión en importes
        try:
            importe = Decimal(str(data['importe']))
        except (InvalidOperation, ValueError):
            return jsonify(success=False, msg="El importe debe ser un número válido"), 400

        cliente = data['cliente'].strip()
        local = data['local'].strip()
        caja = data.get('caja', '').strip() or None  # Caja que recibió el anticipo
        turno = data.get('turno', '').strip() or None  # Turno en que se recibió (solo locales con múltiples turnos)

        # Validar permiso sobre el local específico
        if not can_user_access_local_for_anticipos(local):
            return jsonify(success=False, msg=f"No tenés permisos para crear anticipos en el local '{local}'"), 403

        # Nuevos campos: divisa y adjunto
        divisa = (data.get('divisa') or 'ARS').strip().upper()
        tipo_cambio_fecha = data.get('tipo_cambio_fecha')
        if not tipo_cambio_fecha:
            tipo_cambio_fecha = fecha_pago
        else:
            tipo_cambio_fecha = _normalize_fecha(tipo_cambio_fecha)

        numero_transaccion = (data.get('numero_transaccion') or '').strip() or None
        medio_pago = (data.get('medio_pago') or '').strip() or None
        observaciones = (data.get('observaciones') or '').strip() or None
        adjunto_gcs_path = (data.get('adjunto_gcs_path') or '').strip() or None
        temp_entity_id = (data.get('temp_entity_id') or '').strip() or None

        if importe <= 0:
            return jsonify(success=False, msg="El importe debe ser mayor a cero"), 400

        # Validar divisa
        divisas_permitidas = ['ARS', 'USD', 'EUR', 'BRL', 'CLP', 'UYU']
        if divisa not in divisas_permitidas:
            return jsonify(success=False, msg=f"Divisa no permitida. Usar: {', '.join(divisas_permitidas)}"), 400

        usuario = session.get('username', 'sistema')

        conn = get_db_connection()
        cur = conn.cursor()

        # Obtener medio_pago_id (nuevo campo)
        medio_pago_id = data.get('medio_pago_id')

        # Si no viene medio_pago_id, asignar "Efectivo" por defecto (retrocompatibilidad)
        if not medio_pago_id:
            cur.execute("SELECT id FROM medios_anticipos WHERE nombre = 'Efectivo' LIMIT 1")
            result = cur.fetchone()
            medio_pago_id = result[0] if result else None

        # Validar si el medio de pago es efectivo
        es_efectivo = False
        if medio_pago_id:
            cur.execute("SELECT es_efectivo FROM medios_anticipos WHERE id = %s", (medio_pago_id,))
            result = cur.fetchone()
            es_efectivo = (result and result[0] == 1) if result else False

        # VALIDACIÓN ESTRICTA: Si es efectivo, caja es OBLIGATORIA
        if es_efectivo:
            if not caja:
                cur.close()
                conn.close()
                return jsonify(
                    success=False,
                    msg="⚠️  Caja es obligatoria para anticipos en efectivo. Seleccioná la caja que recibió el dinero."
                ), 400

            # Verificar si el local tiene múltiples turnos
            cur.execute("SELECT turnos FROM locales WHERE local = %s LIMIT 1", (local,))
            result = cur.fetchone()
            turnos_del_local = result[0] if result else None

            # Si el local tiene múltiples turnos (contiene coma), el turno es OBLIGATORIO
            if turnos_del_local and ',' in turnos_del_local:
                if not turno:
                    cur.close()
                    conn.close()
                    return jsonify(
                        success=False,
                        msg=f"⚠️  Turno es obligatorio para anticipos en efectivo en este local. Seleccioná el turno en que se recibió el dinero."
                    ), 400

        # Obtener cotización de divisa si está presente (USD, EUR, BRL, etc.)
        cotizacion_divisa = data.get('cotizacion_divisa')
        if cotizacion_divisa is not None:
            try:
                cotizacion_divisa = Decimal(str(cotizacion_divisa))
            except (InvalidOperation, ValueError):
                return jsonify(success=False, msg="La cotización debe ser un número válido"), 400

        # Insertar anticipo recibido con divisa, medio_pago_id, cotización, caja y turno
        sql = """
            INSERT INTO anticipos_recibidos
            (fecha_pago, fecha_evento, importe, divisa, tipo_cambio_fecha,
             cliente, numero_transaccion, medio_pago, observaciones,
             local, caja, turno, medio_pago_id, cotizacion_divisa, estado, created_by)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'pendiente', %s)
        """
        cur.execute(sql, (fecha_pago, fecha_evento, importe, divisa, tipo_cambio_fecha,
                         cliente, numero_transaccion, medio_pago, observaciones,
                         local, caja, turno, medio_pago_id, cotizacion_divisa, usuario))

        anticipo_id = cur.lastrowid

        # Vincular adjunto si existe
        if adjunto_gcs_path:
            try:
                # CRÍTICO: Usar temp_entity_id para vincular EXACTAMENTE la imagen correcta
                # Esto evita colisiones cuando múltiples usuarios suben imágenes simultáneamente
                if temp_entity_id:
                    # Nueva lógica: vinculación específica por temp_entity_id
                    cur.execute("""
                        UPDATE imagenes_adjuntos
                        SET entity_type = 'anticipo_recibido',
                            entity_id = %s
                        WHERE gcs_path = %s
                          AND entity_type = 'anticipo_recibido_temp'
                          AND entity_id = %s
                          AND estado = 'active'
                    """, (anticipo_id, adjunto_gcs_path, temp_entity_id))

                    rows_affected = cur.rowcount
                    if rows_affected == 0:
                        print(f"⚠️  Warning: No se encontró imagen temporal con temp_entity_id={temp_entity_id}")
                    elif rows_affected > 1:
                        print(f"⚠️  Warning: Se vincularon {rows_affected} imágenes (se esperaba solo 1)")
                else:
                    # Lógica antigua (retrocompatibilidad): buscar por gcs_path sin vincular
                    cur.execute("""
                        UPDATE imagenes_adjuntos
                        SET entity_type = 'anticipo_recibido',
                            entity_id = %s
                        WHERE gcs_path = %s
                          AND (entity_id IS NULL OR entity_id = 0 OR entity_type = 'anticipo_recibido_temp')
                          AND estado = 'active'
                    """, (anticipo_id, adjunto_gcs_path))
            except Exception as e:
                print(f"⚠️  Warning: No se pudo vincular adjunto: {e}")

        conn.commit()

        # Si es efectivo, crear remesa vinculada automáticamente
        remesa_id = None
        if es_efectivo:
            nro_remesa = data.get('nro_remesa', '').strip()
            precinto = data.get('precinto', '').strip()

            if nro_remesa:
                # Auto-agregar columna origen_anticipo_id si no existe
                try:
                    cur.execute("""
                        SELECT COUNT(*) FROM INFORMATION_SCHEMA.COLUMNS
                        WHERE TABLE_SCHEMA = DATABASE()
                          AND TABLE_NAME = 'remesas_trns'
                          AND COLUMN_NAME = 'origen_anticipo_id'
                    """)
                    if cur.fetchone()[0] == 0:
                        cur.execute("ALTER TABLE remesas_trns ADD COLUMN origen_anticipo_id INT NULL")
                        conn.commit()
                        print("[MIGRATE] remesas_trns.origen_anticipo_id agregado")
                except Exception:
                    pass

                # Crear remesa con los mismos datos del anticipo
                monto_usd = None
                if divisa == 'USD':
                    monto_usd = float(importe)

                # Si no se especificó turno, usar el turno real del local (no 'UNI')
                turno_remesa = turno
                if not turno_remesa and turnos_del_local:
                    # Si el local tiene un solo turno, usarlo directamente
                    if ',' not in turnos_del_local:
                        turno_remesa = turnos_del_local.strip()
                    else:
                        turno_remesa = 'UNI'  # fallback si tiene múltiples y no eligió
                turno_remesa = turno_remesa or 'UNI'

                cur.execute("""
                    INSERT INTO remesas_trns
                    (usuario, local, caja, turno, fecha, nro_remesa, precinto, monto, retirada,
                     divisa, monto_usd, cotizacion_divisa, estado_contable, ult_mod, estado, origen_anticipo_id)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 0,
                            %s, %s, %s, 'Local', NOW(), 'revision', %s)
                """, (
                    usuario, local, caja, turno_remesa, fecha_pago,
                    nro_remesa, precinto, float(importe),
                    divisa, monto_usd, float(cotizacion_divisa) if cotizacion_divisa else None,
                    anticipo_id
                ))
                remesa_id = cur.lastrowid
                conn.commit()
                print(f"✅ Remesa {remesa_id} creada automáticamente para anticipo {anticipo_id} (nro: {nro_remesa})")

                # Vincular la imagen del anticipo también como imagen de remesa en la caja
                try:
                    cur_img = conn.cursor(dictionary=True)
                    cur_img.execute("""
                        SELECT id, gcs_path, original_name, mime, size_bytes, subido_por
                        FROM imagenes_adjuntos
                        WHERE entity_type = 'anticipo_recibido'
                          AND entity_id = %s
                          AND estado = 'active'
                        LIMIT 1
                    """, (anticipo_id,))
                    img_row = cur_img.fetchone()
                    cur_img.close()
                    if img_row:
                        cur.execute("""
                            INSERT INTO imagenes_adjuntos
                            (tab, local, caja, turno, fecha,
                             entity_type, entity_id,
                             gcs_path, original_name, mime, size_bytes,
                             subido_por, estado)
                            VALUES ('remesas', %s, %s, %s, %s,
                                    'remesa_anticipo', %s,
                                    %s, %s, %s, %s, %s, 'active')
                        """, (local, caja, turno_remesa, fecha_pago, remesa_id,
                              img_row['gcs_path'], img_row['original_name'],
                              img_row['mime'], img_row['size_bytes'], img_row['subido_por']))
                        conn.commit()
                        print(f"✅ Imagen del anticipo vinculada a remesa en caja {caja}/{turno}/{fecha_pago}")
                    else:
                        print(f"⚠️ No se encontró imagen del anticipo {anticipo_id} para vincular a remesa")
                except Exception as e:
                    print(f"⚠️ Error vinculando imagen a remesa: {e}")
                    import traceback
                    traceback.print_exc()

        # Registrar en auditoría con nuevos campos
        from modules.tabla_auditoria import registrar_auditoria
        registrar_auditoria(
            conn=conn,
            accion='INSERT',
            tabla='anticipos_recibidos',
            registro_id=anticipo_id,
            datos_nuevos={
                'fecha_pago': str(fecha_pago),
                'fecha_evento': str(fecha_evento),
                'importe': importe,
                'divisa': divisa,
                'tipo_cambio_fecha': str(tipo_cambio_fecha),
                'cliente': cliente,
                'local': local,
                'numero_transaccion': numero_transaccion,
                'medio_pago': medio_pago,
                'tiene_adjunto': bool(adjunto_gcs_path),
                'remesa_creada': remesa_id
            },
            descripcion=f"Anticipo recibido creado: {cliente} - {divisa} {importe}" + (f" (Remesa {nro_remesa} creada)" if remesa_id else "")
        )

        # Enviar a Oppen (obtiene OnAccNr). NUNCA bloquea la creacion local: si
        # falla queda oppen_estado='error' y se reintenta con /api/anticipos/<id>/enviar_oppen.
        # Con ANTICIPOS_OPPEN_ENABLED != 1 devuelve skipped y no envia nada.
        oppen = None
        if data.get('enviar_oppen', True) and puede_enviar_anticipos_oppen(user_level):
            try:
                from modules.oppen_integration import crear_anticipo_en_oppen
                oppen = crear_anticipo_en_oppen(conn, anticipo_id, usuario, cust_code=data.get('oppen_custcode'))
            except Exception as e_op:
                print(f"⚠️ Error enviando anticipo {anticipo_id} a Oppen: {e_op}")
                oppen = {'success': False, 'message': str(e_op)}

        cur.close()
        conn.close()

        msg = "Anticipo recibido creado correctamente"
        if remesa_id:
            msg += f". Remesa N° {nro_remesa} creada automaticamente."
        if oppen and not oppen.get('skipped'):
            if oppen.get('success'):
                msg += f". Oppen: anticipo N° {oppen.get('onaccnr')} (recibo {oppen.get('sernr')}, cliente {oppen.get('cust_code')})."
            elif oppen.get('needs_custcode'):
                msg += ". Quedó SIN enviar a Oppen: falta elegir el cliente (usá '→ Oppen' en el listado)."
            else:
                msg += f". ⚠️ No se pudo enviar a Oppen: {oppen.get('message')}"
        return jsonify(success=True, msg=msg, anticipo_id=anticipo_id, remesa_id=remesa_id, oppen=oppen)

    except Exception as e:
        print("❌ ERROR crear_anticipo_recibido:", e)
        import traceback
        traceback.print_exc()
        return jsonify(success=False, msg=str(e)), 500


def puede_enviar_anticipos_oppen(lvl: int) -> bool:
    """Solo auditores (3), jefe de auditoria (5) y soporte (10+) cargan anticipos en Oppen.
    Los roles de anticipos (4 y 6) cargan en la app y el anticipo queda 'Sin enviar'."""
    return lvl in (3, 5) or lvl >= 10


@app.route('/api/anticipos/<int:anticipo_id>/enviar_oppen', methods=['POST'])
@login_required
def api_anticipo_enviar_oppen(anticipo_id):
    """
    Envia (o reintenta) un anticipo ya creado a Oppen y guarda su OnAccNr.
    Idempotente: si ya tiene OnAccNr no reenvia. Solo auditores (puede_enviar_anticipos_oppen).
    """
    if not puede_enviar_anticipos_oppen(get_user_level()):
        return jsonify(success=False, msg="Solo los auditores pueden enviar anticipos a Oppen"), 403

    conn = get_db_connection()
    try:
        from modules.oppen_integration import crear_anticipo_en_oppen
        body = request.get_json(silent=True) or {}
        r = crear_anticipo_en_oppen(conn, anticipo_id, session.get('username'), cust_code=body.get('cust_code'))
        ok = bool(r.get('success'))
        code = 200 if ok else (400 if r.get('needs_custcode') else (409 if r.get('skipped') else 502))
        return jsonify(
            success=ok,
            msg=r.get('message'),
            onaccnr=r.get('onaccnr'),
            sernr=r.get('sernr'),
            cust_code=r.get('cust_code'),
            needs_custcode=bool(r.get('needs_custcode')),
            opciones=r.get('opciones'),
            already=bool(r.get('already')),
            skipped=bool(r.get('skipped')),
        ), code
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify(success=False, msg=str(e)), 500
    finally:
        try: conn.close()
        except Exception: pass


ANTICIPOS_EXPORT_USUARIOS = {'csanchez', 'luisbk'}


def _puede_exportar_anticipos():
    return ((session.get('username') or '').strip().lower() in ANTICIPOS_EXPORT_USUARIOS
            or get_user_level() >= 10)


def _anticipos_solo_lectura():
    return (session.get('role') or '').lower() in ('reporte_bk', 'gestion_ng')


def _anticipos_query(a, user_level):
    """SELECT / FROM / WHERE / ORDER del listado de anticipos (listar y exportar). None = usuario sin locales."""
    estado       = a.get('estado', '').strip()
    local        = a.get('local', '').strip()
    fecha_desde  = a.get('fecha_desde', '').strip()
    fecha_hasta  = a.get('fecha_hasta', '').strip()
    pago_desde   = a.get('pago_desde', '').strip()
    pago_hasta   = a.get('pago_hasta', '').strip()
    cliente      = a.get('cliente', '').strip()
    usuario_f    = a.get('usuario', '').strip()
    divisa       = a.get('divisa', '').strip().upper()
    nro_trans    = a.get('nro_transaccion', '').strip()
    nro_oppen    = a.get('nro_anticipo', '').strip()     # OnAccNr (N de anticipo Oppen)
    oppen        = a.get('oppen', '').strip().lower()     # '', 'creado', 'error', 'pendiente'
    medio_id     = a.get('medio_pago_id', '').strip()
    busqueda     = a.get('q', '').strip()                 # texto libre: cliente / transaccion / observaciones / N oppen
    sort = a.get('sort', 'fecha_evento').strip()
    direccion = 'ASC' if a.get('dir', 'desc').lower() == 'asc' else 'DESC'
    SORT_COLS = {
        'fecha_evento': 'ar.fecha_evento', 'fecha_pago': 'ar.fecha_pago',
        'importe': 'importe_ars', 'cliente': 'ar.cliente', 'local': 'ar.local',
        'created_at': 'ar.created_at', 'nro_anticipo': 'ar.oppen_onaccnr', 'id': 'ar.id',
    }
    order_col = SORT_COLS.get(sort, 'ar.fecha_evento')
    # El desempate va como expresion (ar.id + 0): con MySQL 8.0.41, ORDER BY fecha_evento DESC, id DESC
    # + LIMIT usa "Backward index scan" sobre idx_local_fecha y devuelve la 1ra pagina en orden
    # ascendente (se repetian filas entre paginas). La expresion fuerza un filesort correcto.

    # estado_real: si tiene un consumo registrado en caja es 'consumido' aunque
    # ar.estado diga otra cosa (misma logica que la version anterior, pero en SQL
    # para poder filtrar y paginar server-side).
    base_from = """
        FROM anticipos_recibidos ar
        LEFT JOIN medios_anticipos ma ON ar.medio_pago_id = ma.id
        LEFT JOIN (
            SELECT anticipo_id, COUNT(*) AS n_consumos, MAX(fecha) AS fecha_consumo,
                   MAX(caja) AS caja_consumo, MAX(oppen_consumo_sernr) AS oppen_consumo_sernr
            FROM anticipos_estados_caja
            WHERE estado = 'consumido'
            GROUP BY anticipo_id
        ) ec ON ec.anticipo_id = ar.id
    """
    estado_real_expr = ("CASE WHEN ar.estado = 'eliminado_global' THEN 'eliminado_global' "
                        "WHEN COALESCE(ec.n_consumos,0) > 0 THEN 'consumido' ELSE ar.estado END")
    importe_ars_expr = """CASE WHEN ar.divisa IS NOT NULL AND ar.divisa <> 'ARS' AND ar.cotizacion_divisa IS NOT NULL
                               THEN ar.importe * ar.cotizacion_divisa ELSE ar.importe END"""

    where = " WHERE 1=1"
    params = []

    if user_level == 4:
        allowed_locales = get_user_allowed_locales()
        if not allowed_locales:
            return None
        ph = ','.join(['%s'] * len(allowed_locales))
        where += f" AND ar.local IN ({ph})"
        params.extend(allowed_locales)

    if estado:
        where += f" AND ({estado_real_expr}) = %s"
        params.append(estado)
    if local:
        where += " AND ar.local = %s"; params.append(local)
    if fecha_desde:
        where += " AND ar.fecha_evento >= %s"; params.append(_normalize_fecha(fecha_desde))
    if fecha_hasta:
        where += " AND ar.fecha_evento <= %s"; params.append(_normalize_fecha(fecha_hasta))
    if pago_desde:
        where += " AND ar.fecha_pago >= %s"; params.append(_normalize_fecha(pago_desde))
    if pago_hasta:
        where += " AND ar.fecha_pago <= %s"; params.append(_normalize_fecha(pago_hasta))
    if cliente:
        where += " AND ar.cliente LIKE %s"; params.append(f"%{cliente}%")
    if usuario_f:
        where += " AND ar.created_by LIKE %s"; params.append(f"%{usuario_f}%")
    if divisa:
        where += " AND COALESCE(ar.divisa,'ARS') = %s"; params.append(divisa)
    if nro_trans:
        where += " AND ar.numero_transaccion LIKE %s"; params.append(f"%{nro_trans}%")
    if nro_oppen:
        where += " AND CAST(ar.oppen_onaccnr AS CHAR) LIKE %s"; params.append(f"%{nro_oppen}%")
    if medio_id:
        where += " AND ar.medio_pago_id = %s"; params.append(medio_id)
    if oppen == 'creado':
        where += " AND ar.oppen_onaccnr IS NOT NULL"
    elif oppen == 'error':
        where += " AND ar.oppen_onaccnr IS NULL AND ar.oppen_estado = 'error'"
    elif oppen == 'pendiente':
        where += " AND ar.oppen_onaccnr IS NULL AND (ar.oppen_estado IS NULL OR ar.oppen_estado <> 'error')"
    if busqueda:
        where += """ AND (ar.cliente LIKE %s OR ar.numero_transaccion LIKE %s
                          OR ar.observaciones LIKE %s OR CAST(ar.oppen_onaccnr AS CHAR) LIKE %s
                          OR CAST(ar.id AS CHAR) = %s)"""
        like = f"%{busqueda}%"
        params.extend([like, like, like, like, busqueda])

    select_base = f"""
            ar.id, ar.fecha_pago, ar.fecha_evento, ar.importe, ar.divisa,
            ar.tipo_cambio_fecha, ar.cotizacion_divisa, ar.cliente,
            ar.numero_transaccion, ar.medio_pago_id,
            COALESCE(ma.nombre, ar.medio_pago, '-') AS medio_pago,
            ma.es_efectivo,
            ar.observaciones, ar.local, ar.caja, ar.turno,
            ar.created_by, ar.created_at, ar.updated_by, ar.updated_at,
            ar.deleted_by, ar.deleted_at,
            ar.oppen_sernr, ar.oppen_onaccnr, ar.oppen_estado, ar.oppen_error, ar.oppen_enviado_at, ar.oppen_url,
            ar.oppen_custcode,
            ({estado_real_expr}) AS estado,
            ({importe_ars_expr}) AS importe_ars,
            COALESCE(ec.n_consumos,0) AS n_consumos,
            ec.fecha_consumo, ec.caja_consumo, ec.oppen_consumo_sernr"""
    select = select_base + """,
            (SELECT ab.motivo_eliminacion FROM anticipos_borrados ab
              WHERE ab.anticipo_id = ar.id ORDER BY ab.deleted_at DESC LIMIT 1) AS motivo_eliminacion,
            (SELECT ia.gcs_path FROM imagenes_adjuntos ia
              WHERE ia.entity_type='anticipo_recibido' AND ia.entity_id=ar.id AND ia.estado='active'
              ORDER BY ia.id DESC LIMIT 1) AS adjunto_path,
            (SELECT ia.mime FROM imagenes_adjuntos ia
              WHERE ia.entity_type='anticipo_recibido' AND ia.entity_id=ar.id AND ia.estado='active'
              ORDER BY ia.id DESC LIMIT 1) AS adjunto_mime
    """
    return {
        'select': select, 'select_base': select_base, 'from': base_from, 'where': where, 'params': params,
        'estado_real_expr': estado_real_expr, 'importe_ars_expr': importe_ars_expr,
        'order': f"{order_col} {direccion}, (ar.id + 0) DESC",
    }


@app.route('/api/anticipos_recibidos/listar', methods=['GET'])
@login_required
def listar_anticipos_recibidos():
    """
    Listar anticipos recibidos según permisos del usuario.
    - auditores (nivel 3): ven todos los anticipos
    - anticipos (nivel 4): solo ve anticipos de sus locales asignados
    - admin_anticipos (nivel 6): ve todos los anticipos

    Params:
    - estado: (opcional) 'pendiente', 'consumido', 'eliminado_global'
    - local: (opcional) filtrar por local
    - fecha_desde, fecha_hasta: (opcional) filtrar por fecha_evento
    """
    user_level = get_user_level()
    if user_level < 3:
        return jsonify(success=False, msg="No tenés permisos para ver anticipos recibidos"), 403

    a = request.args
    try:
        page = max(1, int(a.get('page', 1)))
    except ValueError:
        page = 1
    try:
        per_page = int(a.get('per_page', 25))
    except ValueError:
        per_page = 25
    per_page = max(5, min(per_page, 200))

    try:
        conn = get_db_connection()
        from modules.oppen_integration import _ensure_anticipos_oppen_columns
        _ensure_anticipos_oppen_columns(conn)
        cur = conn.cursor(dictionary=True)

        q = _anticipos_query(a, user_level)
        if q is None:
            return jsonify(success=True, anticipos=[], total=0, page=1, per_page=per_page, pages=0, stats={})
        base_from, where, params = q['from'], q['where'], q['params']
        estado_real_expr, importe_ars_expr = q['estado_real_expr'], q['importe_ars_expr']

        # Total + stats sobre el conjunto filtrado (sin paginar)
        cur.execute(f"""
            SELECT COUNT(*) AS total,
                   SUM(CASE WHEN ({estado_real_expr}) = 'pendiente' THEN 1 ELSE 0 END) AS n_pendientes,
                   SUM(CASE WHEN ({estado_real_expr}) = 'consumido' THEN 1 ELSE 0 END) AS n_consumidos,
                   SUM(CASE WHEN ({estado_real_expr}) = 'eliminado_global' THEN 1 ELSE 0 END) AS n_eliminados,
                   COALESCE(SUM(CASE WHEN ({estado_real_expr}) = 'pendiente' THEN ({importe_ars_expr}) ELSE 0 END),0) AS monto_pendiente,
                   COALESCE(SUM(CASE WHEN ({estado_real_expr}) = 'consumido' THEN ({importe_ars_expr}) ELSE 0 END),0) AS monto_consumido,
                   SUM(CASE WHEN ar.oppen_onaccnr IS NOT NULL THEN 1 ELSE 0 END) AS n_oppen_ok,
                   SUM(CASE WHEN ar.oppen_onaccnr IS NULL AND ar.oppen_estado = 'error' THEN 1 ELSE 0 END) AS n_oppen_error
            {base_from}{where}
        """, params)
        st = cur.fetchone() or {}
        total = int(st.get('total') or 0)
        pages = max(1, (total + per_page - 1) // per_page)
        if page > pages:
            page = pages
        offset = (page - 1) * per_page

        cur.execute(f"""
            SELECT {q['select']}
            {base_from}{where}
            ORDER BY {q['order']}
            LIMIT %s OFFSET %s
        """, params + [per_page, offset])
        rows = cur.fetchall() or []

        from urllib.parse import quote as _q
        anticipos = []
        for r in rows:
            x = dict(r)
            for f in ('fecha_pago', 'fecha_evento', 'tipo_cambio_fecha', 'fecha_consumo'):
                if x.get(f) is not None:
                    x[f] = x[f].strftime('%Y-%m-%d') if hasattr(x[f], 'strftime') else str(x[f])
            for f in ('created_at', 'updated_at', 'deleted_at', 'oppen_enviado_at'):
                if x.get(f) is not None:
                    x[f] = x[f].isoformat() if hasattr(x[f], 'isoformat') else str(x[f])
            for f in ('importe', 'cotizacion_divisa', 'importe_ars'):
                if x.get(f) is not None:
                    x[f] = float(x[f])
            x['tiene_adjunto'] = 1 if x.get('adjunto_path') else 0
            # URL inline SIEMPRE via /files/view (sirve el binario con Content-Disposition inline;
            # las signed URLs fallan en Cloud Run y el navegador terminaba descargando).
            x['adjunto_url'] = f"/files/view?id={_q(x['adjunto_path'], safe='')}" if x.get('adjunto_path') else None
            x['es_efectivo'] = int(x.get('es_efectivo') or 0)
            anticipos.append(x)

        cur.close()
        conn.close()

        return jsonify(
            success=True,
            anticipos=anticipos,
            total=total, page=page, per_page=per_page, pages=pages,
            stats={
                'pendientes': int(st.get('n_pendientes') or 0),
                'consumidos': int(st.get('n_consumidos') or 0),
                'eliminados': int(st.get('n_eliminados') or 0),
                'monto_pendiente': float(st.get('monto_pendiente') or 0),
                'monto_consumido': float(st.get('monto_consumido') or 0),
                'oppen_ok': int(st.get('n_oppen_ok') or 0),
                'oppen_error': int(st.get('n_oppen_error') or 0),
            },
        )

    except Exception as e:
        print("❌ ERROR listar_anticipos_recibidos:", e)
        import traceback
        traceback.print_exc()
        return jsonify(success=False, msg=str(e)), 500


@app.route('/api/anticipos_recibidos/exportar', methods=['GET'])
@login_required
def exportar_anticipos_recibidos():
    """Excel con todos los anticipos que cumplen los filtros del listado (sin paginar)."""
    if not _puede_exportar_anticipos():
        return jsonify(success=False, msg="No tenés permiso para descargar anticipos"), 403

    from io import BytesIO
    from urllib.parse import quote as _q
    import openpyxl
    from openpyxl.styles import Font, PatternFill, Alignment

    conn = None
    try:
        conn = get_db_connection()
        from modules.oppen_integration import _ensure_anticipos_oppen_columns
        _ensure_anticipos_oppen_columns(conn)
        cur = conn.cursor(dictionary=True)
        q = _anticipos_query(request.args, get_user_level())
        rows, adjuntos, motivos = [], {}, {}
        if q is not None:
            cur.execute(f"SELECT {q['select_base']} {q['from']}{q['where']} ORDER BY {q['order']}", q['params'])
            rows = cur.fetchall() or []
            # Por separado: como subconsulta por fila tarda ~20ms c/u (no usa idx_entity)
            cur.execute("""SELECT entity_id, gcs_path FROM imagenes_adjuntos
                           WHERE entity_type = 'anticipo_recibido' AND estado = 'active' ORDER BY id""")
            adjuntos = {str(x['entity_id']): x['gcs_path'] for x in cur.fetchall()}
            cur.execute("SELECT anticipo_id, motivo_eliminacion FROM anticipos_borrados ORDER BY deleted_at, id")
            motivos = {x['anticipo_id']: x['motivo_eliminacion'] for x in cur.fetchall()}
        cur.close()
    except Exception as e:
        print("❌ ERROR exportar_anticipos_recibidos:", e)
        import traceback
        traceback.print_exc()
        return jsonify(success=False, msg=str(e)), 500
    finally:
        if conn:
            conn.close()

    ESTADOS = {'pendiente': 'Pendiente', 'consumido': 'Consumido', 'eliminado_global': 'Eliminado'}
    num = lambda v: float(v) if v is not None else None
    base_url = request.host_url.rstrip('/') if request.host.startswith(('localhost', '127.')) else f"https://{request.host}"

    headers = [
        "ID", "Estado", "Local", "Cliente", "Fecha de pago", "Fecha del evento",
        "Importe", "Divisa", "Cotización", "Importe ARS", "Medio de pago", "N° transacción",
        "Observaciones", "Caja", "Turno", "Cargado por", "Fecha de carga",
        "Fecha de consumo", "Caja de consumo", "Oppen", "N° anticipo Oppen", "Recibo Oppen",
        "Cliente Oppen", "Recibo de consumo Oppen", "Error Oppen",
        "Editado por", "Fecha de edición", "Eliminado por", "Fecha de eliminación", "Motivo de eliminación",
        "Comprobante",
    ]
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Anticipos"
    ws.append(headers)
    hfont = Font(bold=True, color="FFFFFF")
    hfill = PatternFill(start_color="1F4E78", end_color="1F4E78", fill_type="solid")
    for ci in range(1, len(headers) + 1):
        c = ws.cell(row=1, column=ci)
        c.font = hfont
        c.fill = hfill
        c.alignment = Alignment(horizontal='center')

    for r in rows:
        estado = r.get('estado')
        if r.get('oppen_onaccnr'):
            oppen = 'Creado'
        elif estado == 'eliminado_global':
            oppen = ''
        elif r.get('oppen_estado') == 'error':
            oppen = 'Error'
        else:
            oppen = 'Sin enviar'
        consumido = estado == 'consumido'
        adjunto = adjuntos.get(str(r['id']))
        ws.append([
            r['id'], ESTADOS.get(estado, estado), r.get('local'), r.get('cliente'),
            r.get('fecha_pago'), r.get('fecha_evento'),
            num(r.get('importe')), r.get('divisa') or 'ARS', num(r.get('cotizacion_divisa')), num(r.get('importe_ars')),
            r.get('medio_pago'), r.get('numero_transaccion'), r.get('observaciones'),
            r.get('caja'), r.get('turno'), r.get('created_by'), r.get('created_at'),
            r.get('fecha_consumo') if consumido else None, r.get('caja_consumo') if consumido else None,
            oppen, r.get('oppen_onaccnr'), r.get('oppen_sernr'), r.get('oppen_custcode'), r.get('oppen_consumo_sernr'),
            r.get('oppen_error') if oppen == 'Error' else None,
            r.get('updated_by'), r.get('updated_at'),
            r.get('deleted_by'), r.get('deleted_at'),
            motivos.get(r['id']) if estado == 'eliminado_global' else None,
            'Ver' if adjunto else None,
        ])
        if adjunto:
            c = ws.cell(row=ws.max_row, column=len(headers))
            c.hyperlink = f"{base_url}/files/view?id={_q(adjunto, safe='')}"
            c.style = 'Hyperlink'

    fechas = {5, 6, 18}
    fechas_hora = {17, 27, 29}
    montos = {7, 10}
    for ci in range(1, len(headers) + 1):
        fmt = ('DD/MM/YYYY' if ci in fechas else 'DD/MM/YYYY HH:MM' if ci in fechas_hora
               else '#,##0.00' if ci in montos else '#,##0.0000' if ci == 9 else None)
        if fmt:
            for row in ws.iter_rows(min_row=2, min_col=ci, max_col=ci):
                row[0].number_format = fmt
    for col in ws.columns:
        max_len = max((len(str(c.value)) for c in list(col)[:300] if c.value is not None), default=8)
        ws.column_dimensions[col[0].column_letter].width = min(max(max_len, 10) + 2, 45)
    ws.freeze_panes = 'A2'
    ws.auto_filter.ref = ws.dimensions

    bio = BytesIO()
    wb.save(bio)
    bio.seek(0)
    filename = "anticipos_" + datetime.now(pytz.timezone('America/Argentina/Buenos_Aires')).strftime('%Y-%m-%d_%H%M') + ".xlsx"
    return Response(
        bio.read(),
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        headers={'Content-Disposition': 'attachment; filename="' + filename + '"'}
    )


@app.route('/api/anticipos_recibidos/editar/<int:anticipo_id>', methods=['PUT'])
@login_required
def editar_anticipo_recibido(anticipo_id):
    """
    Edita un anticipo no eliminado. Nivel >= 3.
    - Pendiente: todos los campos (salvo restricciones de abajo).
    - Consumido en caja: solo auditores (no el rol anticipos) y solo medio de pago
      y datos descriptivos (cliente, fecha de pago, N transaccion, observaciones);
      importe, divisa, cotizacion y fecha de evento quedan fijos.
    - Ya en Oppen (OnAccNr): no cambia importe/divisa/cotizacion/medio (sin PUT alla).
    - Medio de pago: no se puede pasar de/a Efectivo (remesa espejo de la caja).
    """
    user_level = get_user_level()
    if user_level < 3:
        return jsonify(success=False, msg="No tenés permisos para editar anticipos"), 403

    data = request.get_json() or {}
    usuario = session.get('username', 'sistema')
    conn = get_db_connection()
    cur = conn.cursor(dictionary=True)
    try:
        cur.execute("SELECT * FROM anticipos_recibidos WHERE id = %s", (anticipo_id,))
        ant = cur.fetchone()
        if not ant:
            return jsonify(success=False, msg="Anticipo no encontrado"), 404
        if not can_user_access_local_for_anticipos(ant['local']):
            return jsonify(success=False, msg="No tenés permisos sobre el local de este anticipo"), 403
        if ant['estado'] == 'eliminado_global':
            return jsonify(success=False, msg="No se puede editar un anticipo eliminado"), 400
        cur.execute("SELECT COUNT(*) AS n FROM anticipos_estados_caja WHERE anticipo_id=%s AND estado='consumido'", (anticipo_id,))
        consumido = (cur.fetchone() or {}).get('n', 0) > 0
        if consumido and user_level == 4:
            return jsonify(success=False, msg="El anticipo ya se consumió en una caja: solo un auditor puede corregirlo"), 403

        from decimal import Decimal, InvalidOperation
        en_oppen = bool(ant.get('oppen_onaccnr'))
        sets, vals, cambios = [], [], {}

        def _set(col, val):
            sets.append(f"{col}=%s"); vals.append(val); cambios[col] = val

        def _dec(v):
            try:
                return Decimal(str(v))
            except (InvalidOperation, ValueError, TypeError):
                return None

        def _fecha_txt(v):
            # _normalize_fecha puede devolver date o str segun la definicion vigente: comparar como YYYY-MM-DD
            if v is None or v == '':
                return None
            n = _normalize_fecha(v)
            return str(n)[:10] if n else None

        if data.get('fecha_pago'):
            fp = _normalize_fecha(data['fecha_pago'])
            if _fecha_txt(fp) != _fecha_txt(ant.get('fecha_pago')):
                _set('fecha_pago', fp)
        if data.get('fecha_evento'):
            fe = _normalize_fecha(data['fecha_evento'])
            if _fecha_txt(fe) != _fecha_txt(ant.get('fecha_evento')):
                if consumido:
                    return jsonify(success=False, msg="Ya se consumió en una caja: no se puede cambiar la fecha del evento"), 409
                _set('fecha_evento', fe)
        if data.get('cliente') is not None and data['cliente'].strip():
            _set('cliente', data['cliente'].strip())
        if 'numero_transaccion' in data:
            _set('numero_transaccion', (data.get('numero_transaccion') or '').strip() or None)
        if 'observaciones' in data:
            _set('observaciones', (data.get('observaciones') or '').strip() or None)

        # Importe / divisa / cotizacion (se comparan como numero, no como texto)
        campos_monto = {}
        if data.get('importe') not in (None, ''):
            imp = _dec(data['importe'])
            if imp is None:
                return jsonify(success=False, msg="El importe debe ser un número válido"), 400
            if imp <= 0:
                return jsonify(success=False, msg="El importe debe ser mayor a cero"), 400
            if imp != _dec(ant.get('importe')):
                campos_monto['importe'] = imp
        if data.get('divisa'):
            dv = data['divisa'].strip().upper()
            if dv != (ant.get('divisa') or 'ARS'):
                campos_monto['divisa'] = dv
        if data.get('cotizacion_divisa') not in (None, ''):
            cot = _dec(data['cotizacion_divisa'])
            if cot is None:
                return jsonify(success=False, msg="La cotización debe ser un número válido"), 400
            if cot != _dec(ant.get('cotizacion_divisa')):
                campos_monto['cotizacion_divisa'] = cot
        if campos_monto:
            if en_oppen:
                return jsonify(success=False,
                               msg=f"Este anticipo ya está en Oppen (N° {ant['oppen_onaccnr']}): no se puede cambiar importe, "
                                   f"divisa ni cotización. Se corrige en Oppen con un contra-recibo."), 409
            if consumido:
                return jsonify(success=False, msg="Ya se consumió en una caja: no se puede cambiar importe, divisa ni cotización"), 409
            cur.execute("SELECT id FROM remesas_trns WHERE origen_anticipo_id = %s LIMIT 1", (anticipo_id,))
            if cur.fetchone():
                return jsonify(success=False,
                               msg="Este anticipo en efectivo tiene una remesa espejo en la caja: no se puede cambiar "
                                   "importe, divisa ni cotización. Eliminalo y volvé a crearlo."), 409
            for k, v in campos_monto.items():
                _set(k, v)

        # Medio de pago
        if data.get('medio_pago_id'):
            nuevo_medio = int(data['medio_pago_id'])
            if nuevo_medio != (ant.get('medio_pago_id') or 0):
                if en_oppen:
                    return jsonify(success=False,
                                   msg=f"Este anticipo ya está en Oppen (N° {ant['oppen_onaccnr']}): el medio de pago quedó fijo allá. "
                                       f"Se corrige en Oppen con un contra-recibo."), 409
                cur.execute("SELECT id, nombre, COALESCE(es_efectivo,0) AS es_efectivo, activo FROM medios_anticipos WHERE id IN (%s, %s)",
                            (nuevo_medio, ant.get('medio_pago_id') or 0))
                ms = {r['id']: r for r in cur.fetchall() or []}
                nuevo = ms.get(nuevo_medio)
                if not nuevo or not nuevo['activo']:
                    return jsonify(success=False, msg="Medio de pago inválido o inactivo"), 400
                viejo_ef = int((ms.get(ant.get('medio_pago_id')) or {}).get('es_efectivo') or 0)
                if viejo_ef or int(nuevo['es_efectivo']):
                    return jsonify(success=False,
                                   msg="No se puede pasar de/a Efectivo: cambia la remesa de la caja. Eliminá el anticipo y volvé a cargarlo."), 409
                _set('medio_pago_id', nuevo_medio)
                _set('medio_pago', nuevo['nombre'])

        adjunto_gcs_path = (data.get('adjunto_gcs_path') or '').strip() or None
        temp_entity_id = (data.get('temp_entity_id') or '').strip() or None
        delete_adjunto = bool(data.get('delete_adjunto')) or bool(adjunto_gcs_path)

        if not sets and not delete_adjunto:
            return jsonify(success=False, msg="Sin cambios"), 400

        if sets:
            sets.append("updated_by=%s"); vals.append(usuario)
            sets.append("updated_at=NOW()")
            vals.append(anticipo_id)
            cur.execute(f"UPDATE anticipos_recibidos SET {', '.join(sets)} WHERE id=%s", vals)

        if delete_adjunto:
            cur.execute("""UPDATE imagenes_adjuntos SET estado='deleted'
                           WHERE entity_type='anticipo_recibido' AND entity_id=%s AND estado='active'""",
                        (anticipo_id,))
            cambios['adjunto'] = 'reemplazado' if adjunto_gcs_path else 'eliminado'
        if adjunto_gcs_path:
            if temp_entity_id:
                cur.execute("""UPDATE imagenes_adjuntos SET entity_type='anticipo_recibido', entity_id=%s
                               WHERE gcs_path=%s AND entity_type='anticipo_recibido_temp' AND entity_id=%s AND estado='active'""",
                            (anticipo_id, adjunto_gcs_path, temp_entity_id))
            else:
                cur.execute("""UPDATE imagenes_adjuntos SET entity_type='anticipo_recibido', entity_id=%s
                               WHERE gcs_path=%s AND entity_type='anticipo_recibido_temp' AND estado='active'""",
                            (anticipo_id, adjunto_gcs_path))
        conn.commit()

        from modules.tabla_auditoria import registrar_auditoria
        registrar_auditoria(
            conn=conn, accion='UPDATE', tabla='anticipos_recibidos', registro_id=anticipo_id,
            datos_anteriores={k: (str(ant.get(k)) if ant.get(k) is not None else None) for k in cambios},
            datos_nuevos={k: (str(v) if v is not None else None) for k, v in cambios.items()},
            descripcion=f"Anticipo editado: {ant['cliente']} ({', '.join(cambios.keys())})",
        )
        return jsonify(success=True, msg="Anticipo actualizado")
    except Exception as e:
        import traceback; traceback.print_exc()
        return jsonify(success=False, msg=str(e)), 500
    finally:
        try: cur.close()
        except Exception: pass
        try: conn.close()
        except Exception: pass


@app.route('/api/anticipos_recibidos/<int:anticipo_id>/medio_pago', methods=['PUT'])
@login_required
def api_anticipo_cambiar_medio(anticipo_id):
    """
    Corrige el medio de pago de un anticipo (auditores: nivel 3, 5 y 6+; no el rol anticipos).
    Vale aunque ya este consumido, mientras NO haya viajado a Oppen (el recibo de
    anticipo no se puede editar alla). No permite pasar de/a Efectivo: eso crea o
    borra la remesa espejo de la caja (hay que eliminar y volver a cargar).
    Body: {medio_pago_id, motivo?}
    """
    lvl = get_user_level()
    if lvl < 3 or lvl == 4:
        return jsonify(success=False, msg="Solo auditores pueden cambiar el medio de pago"), 403
    data = request.get_json() or {}
    try:
        nuevo_id = int(data.get('medio_pago_id') or 0)
    except (TypeError, ValueError):
        nuevo_id = 0
    if not nuevo_id:
        return jsonify(success=False, msg="Elegí el nuevo medio de pago"), 400
    motivo = (data.get('motivo') or '').strip()[:200]
    usuario = session.get('username', 'sistema')

    conn = get_db_connection()
    cur = conn.cursor(dictionary=True)
    try:
        cur.execute("""
            SELECT a.id, a.local, a.cliente, a.estado, a.medio_pago_id, a.oppen_onaccnr,
                   m.nombre AS medio_nombre, COALESCE(m.es_efectivo, 0) AS es_efectivo
            FROM anticipos_recibidos a LEFT JOIN medios_anticipos m ON m.id = a.medio_pago_id
            WHERE a.id = %s
        """, (anticipo_id,))
        a = cur.fetchone()
        if not a:
            return jsonify(success=False, msg="Anticipo no encontrado"), 404
        if a['estado'] == 'eliminado_global':
            return jsonify(success=False, msg="El anticipo está eliminado"), 400
        if a.get('oppen_onaccnr'):
            return jsonify(success=False,
                           msg=f"Ya está en Oppen (N° {a['oppen_onaccnr']}): el medio quedó fijo allá. "
                               f"Se corrige en Oppen con un contra-recibo."), 409
        cur.execute("SELECT id, nombre, COALESCE(es_efectivo, 0) AS es_efectivo, activo FROM medios_anticipos WHERE id = %s", (nuevo_id,))
        nuevo = cur.fetchone()
        if not nuevo or not nuevo['activo']:
            return jsonify(success=False, msg="Medio de pago inválido o inactivo"), 400
        if int(nuevo['es_efectivo']) != int(a['es_efectivo']):
            return jsonify(success=False,
                           msg="No se puede pasar de/a Efectivo: cambia la remesa de la caja. Eliminá el anticipo y volvé a cargarlo."), 409
        if nuevo_id == a['medio_pago_id']:
            return jsonify(success=False, msg="Es el mismo medio de pago"), 400

        cur.execute("""UPDATE anticipos_recibidos SET medio_pago_id = %s, medio_pago = %s, updated_by = %s, updated_at = NOW()
                       WHERE id = %s""", (nuevo_id, nuevo['nombre'], usuario, anticipo_id))
        conn.commit()
        try:
            from modules.tabla_auditoria import registrar_auditoria
            registrar_auditoria(conn=conn, accion='UPDATE', tabla='anticipos_recibidos', registro_id=anticipo_id,
                                datos_anteriores={'medio_pago_id': a['medio_pago_id'], 'medio_pago': a['medio_nombre']},
                                datos_nuevos={'medio_pago_id': nuevo_id, 'medio_pago': nuevo['nombre'], 'motivo': motivo or None},
                                descripcion=f"Cambio de medio de pago del anticipo de {a['cliente']}: {a['medio_nombre']} -> {nuevo['nombre']}")
        except Exception as e_aud:
            print(f"⚠️ auditoria cambio medio: {e_aud}")
        return jsonify(success=True, msg=f"Medio de pago cambiado: {a['medio_nombre'] or '-'} → {nuevo['nombre']}")
    except Exception as e:
        import traceback; traceback.print_exc()
        return jsonify(success=False, msg=str(e)), 500
    finally:
        try: cur.close()
        except Exception: pass
        try: conn.close()
        except Exception: pass


@app.route('/api/medios_anticipos/paymodes', methods=['GET'])
@login_required
def api_medios_anticipos_paymodes():
    """
    PayModes de Oppen para anticipos. Nivel >= 3.
    Sin ?local: cada medio activo con su PayMode default y en cuantos locales tiene override.
    Con ?local=X: ademas el override de ese local (paymode_local, NULL si usa el default).
    """
    if get_user_level() < 3:
        return jsonify(success=False, msg="No tenés permisos"), 403
    local = (request.args.get('local') or '').strip()
    conn = get_db_connection()
    try:
        from modules.oppen_integration import _ensure_anticipos_oppen_columns, ANTICIPOS_PAYMODE_DEFAULT
        _ensure_anticipos_oppen_columns(conn)
        cur = conn.cursor(dictionary=True)
        cur.execute("""
            SELECT m.id, m.nombre, m.es_efectivo, m.paymode_oppen,
                   (SELECT COUNT(*) FROM anticipos_paymode_local pl WHERE pl.medio_pago_id = m.id) AS n_overrides,
                   (SELECT pl.paymode_oppen FROM anticipos_paymode_local pl
                     WHERE pl.medio_pago_id = m.id AND pl.local = %s LIMIT 1) AS paymode_local
            FROM medios_anticipos m
            WHERE m.activo = 1
            ORDER BY CASE m.nombre WHEN 'Efectivo' THEN 1 ELSE 2 END, m.nombre
        """, (local or '',))
        medios = cur.fetchall() or []
        cur.execute("""
            SELECT pl.local, m.nombre AS medio, pl.paymode_oppen, pl.updated_by, pl.updated_at
            FROM anticipos_paymode_local pl JOIN medios_anticipos m ON m.id = pl.medio_pago_id
            ORDER BY pl.local, m.nombre
        """)
        overrides = cur.fetchall() or []
        for o in overrides:
            if o.get('updated_at') is not None:
                o['updated_at'] = o['updated_at'].isoformat() if hasattr(o['updated_at'], 'isoformat') else str(o['updated_at'])
        cur.close()
        return jsonify(success=True, medios=medios, overrides=overrides, default_global=ANTICIPOS_PAYMODE_DEFAULT, local=local)
    except Exception as e:
        return jsonify(success=False, msg=str(e)), 500
    finally:
        try: conn.close()
        except Exception: pass


@app.route('/api/medios_anticipos/<int:medio_id>/paymode_oppen', methods=['PUT'])
@login_required
def api_medio_anticipo_paymode(medio_id):
    """
    Edita el PayMode de Oppen de un medio de pago de anticipos. Nivel >= 3.
    Body: {paymode_oppen, local?}
      - sin local: cambia el default del medio (medios_anticipos.paymode_oppen).
      - con local: crea/actualiza el override para ese local; paymode vacio lo borra
        (vuelve a usar el default).
    """
    if get_user_level() < 3:
        return jsonify(success=False, msg="No tenés permisos"), 403
    data = request.get_json() or {}
    paymode = (data.get('paymode_oppen') or '').strip().upper()
    local = (data.get('local') or '').strip()
    if len(paymode) > 30:
        return jsonify(success=False, msg="PayMode inválido (máximo 30 caracteres)"), 400
    if not local and not paymode:
        return jsonify(success=False, msg="PayMode requerido"), 400
    usuario = session.get('username', 'sistema')
    conn = get_db_connection()
    try:
        from modules.oppen_integration import _ensure_anticipos_oppen_columns
        _ensure_anticipos_oppen_columns(conn)
        cur = conn.cursor()
        cur.execute("SELECT nombre FROM medios_anticipos WHERE id=%s", (medio_id,))
        r = cur.fetchone()
        if not r:
            return jsonify(success=False, msg="Medio de pago no encontrado"), 404
        medio_nombre = r[0]

        if not local:
            cur.execute("UPDATE medios_anticipos SET paymode_oppen=%s WHERE id=%s", (paymode, medio_id))
            conn.commit()
            msg = f"PayMode default de {medio_nombre}: {paymode}"
        elif paymode:
            cur.execute("""
                INSERT INTO anticipos_paymode_local (local, medio_pago_id, paymode_oppen, updated_by, updated_at)
                VALUES (%s, %s, %s, %s, NOW())
                ON DUPLICATE KEY UPDATE paymode_oppen=VALUES(paymode_oppen), updated_by=VALUES(updated_by), updated_at=NOW()
            """, (local, medio_id, paymode, usuario))
            conn.commit()
            msg = f"{local} · {medio_nombre}: {paymode}"
        else:
            cur.execute("DELETE FROM anticipos_paymode_local WHERE local=%s AND medio_pago_id=%s", (local, medio_id))
            conn.commit()
            msg = f"{local} · {medio_nombre}: vuelve a usar el default"
        cur.close()
        try:
            from modules.tabla_auditoria import registrar_auditoria
            registrar_auditoria(conn=conn, accion='UPDATE', tabla='anticipos_paymode_local' if local else 'medios_anticipos',
                                registro_id=medio_id,
                                datos_nuevos={'local': local or None, 'medio': medio_nombre, 'paymode_oppen': paymode or None},
                                descripcion=f"PayMode Oppen anticipos: {msg}")
        except Exception as e_aud:
            print(f"⚠️ auditoria paymode: {e_aud}")
        return jsonify(success=True, msg=msg, paymode_oppen=paymode or None, local=local or None)
    except Exception as e:
        return jsonify(success=False, msg=str(e)), 500
    finally:
        try: conn.close()
        except Exception: pass


@app.route('/api/anticipos_recibidos/<int:anticipo_id>/adjunto', methods=['GET'])
@login_required
def obtener_adjunto_anticipo(anticipo_id):
    """
    Obtener el adjunto (comprobante) de un anticipo específico.
    Devuelve el gcs_path y view_url del adjunto vinculado al anticipo.
    """
    try:
        conn = get_db_connection()
        cur = conn.cursor(dictionary=True)

        # Buscar el adjunto vinculado a este anticipo
        cur.execute("""
            SELECT
                ia.gcs_path,
                ia.original_name,
                ia.mime,
                ia.size_bytes
            FROM imagenes_adjuntos ia
            WHERE ia.entity_type = 'anticipo_recibido'
              AND ia.entity_id = %s
              AND ia.estado = 'active'
            LIMIT 1
        """, (anticipo_id,))

        adjunto = cur.fetchone()

        if not adjunto:
            return jsonify(success=False, msg='No se encontró comprobante adjunto'), 404

        # Construir view_url (usar el endpoint /files/view)
        from urllib.parse import quote
        gcs_path = adjunto['gcs_path']
        view_url = f"/files/view?id={quote(gcs_path)}"

        return jsonify(
            success=True,
            adjunto={
                'gcs_path': gcs_path,
                'original_name': adjunto['original_name'],
                'mime': adjunto['mime'],
                'size_bytes': adjunto['size_bytes'],
                'view_url': view_url
            }
        )

    except Exception as e:
        print(f"Error al obtener adjunto del anticipo {anticipo_id}: {e}")
        return jsonify(success=False, msg=str(e)), 500
    finally:
        try: cur.close()
        except: pass
        try: conn.close()
        except: pass


@app.route('/api/anticipos_borrados/listar', methods=['GET'])
@login_required
def listar_anticipos_borrados():
    """
    Listar anticipos borrados (historial de eliminaciones).
    Accesible para:
    - Auditores (nivel 3+): ven todos
    - Rol anticipos (nivel 5+): ven los de sus locales asignados

    Params opcionales:
    - local: filtrar por local
    - fecha_desde, fecha_hasta: filtrar por fecha_evento
    - deleted_by: filtrar por usuario que borró
    - estado_original: 'pendiente' o 'consumido'
    """
    user_level = get_user_level()
    if user_level < 3:
        return jsonify(success=False, msg="No tenés permisos para ver anticipos borrados"), 403

    try:
        conn = get_db_connection()
        cur = conn.cursor(dictionary=True)

        # Construir query con filtros
        where_clauses = []
        params = []

        # Filtro por local
        local_param = request.args.get('local')
        if local_param:
            where_clauses.append("ab.local = %s")
            params.append(local_param)

        # Filtro por fechas
        fecha_desde = request.args.get('fecha_desde')
        fecha_hasta = request.args.get('fecha_hasta')
        if fecha_desde:
            fecha_desde_norm = _normalize_fecha(fecha_desde)
            where_clauses.append("ab.fecha_evento >= %s")
            params.append(fecha_desde_norm)
        if fecha_hasta:
            fecha_hasta_norm = _normalize_fecha(fecha_hasta)
            where_clauses.append("ab.fecha_evento <= %s")
            params.append(fecha_hasta_norm)

        # Filtro por usuario que borró
        deleted_by_param = request.args.get('deleted_by')
        if deleted_by_param:
            where_clauses.append("ab.deleted_by = %s")
            params.append(deleted_by_param)

        # Filtro por estado original
        estado_original_param = request.args.get('estado_original')
        if estado_original_param:
            where_clauses.append("ab.estado_original = %s")
            params.append(estado_original_param)

        # Si es rol anticipos (nivel 5), solo ver anticipos de sus locales asignados
        if user_level == 5:
            user_id = session.get('user_id')
            cur.execute("""
                SELECT local
                FROM user_locales
                WHERE user_id = %s
            """, (user_id,))
            locales_usuario = [r['local'] for r in cur.fetchall()]

            if locales_usuario:
                placeholders = ','.join(['%s'] * len(locales_usuario))
                where_clauses.append(f"ab.local IN ({placeholders})")
                params.extend(locales_usuario)
            else:
                # Si no tiene locales asignados, no puede ver nada
                return jsonify(success=True, anticipos_borrados=[])

        where_sql = "WHERE " + " AND ".join(where_clauses) if where_clauses else ""

        query = f"""
            SELECT
                ab.*,
                ma.nombre AS medio_pago_nombre
            FROM anticipos_borrados ab
            LEFT JOIN medios_anticipos ma ON ab.medio_pago_id = ma.id
            {where_sql}
            ORDER BY ab.deleted_at DESC
        """

        cur.execute(query, params)
        anticipos_borrados = cur.fetchall()

        # Convertir fechas y decimales a formatos serializables
        for ab in anticipos_borrados:
            # Convertir fechas a string
            for campo in ['fecha_pago', 'fecha_evento', 'tipo_cambio_fecha']:
                if ab.get(campo):
                    if hasattr(ab[campo], 'strftime'):
                        ab[campo] = ab[campo].strftime('%Y-%m-%d')
                    else:
                        ab[campo] = str(ab[campo])

            # Convertir timestamps
            for campo in ['deleted_at', 'created_at', 'registro_creado_at']:
                if ab.get(campo):
                    if hasattr(ab[campo], 'isoformat'):
                        ab[campo] = ab[campo].isoformat()
                    else:
                        ab[campo] = str(ab[campo])

            # Convertir Decimal a float
            if ab.get('importe'):
                ab['importe'] = float(ab['importe'])
            if ab.get('cotizacion_divisa'):
                ab['cotizacion_divisa'] = float(ab['cotizacion_divisa'])

        cur.close()
        conn.close()

        return jsonify(success=True, anticipos_borrados=anticipos_borrados)

    except Exception as e:
        print("❌ ERROR listar_anticipos_borrados:", e)
        import traceback
        traceback.print_exc()
        return jsonify(success=False, msg=str(e)), 500


@app.route('/api/anticipos_recibidos/eliminar/<int:anticipo_id>', methods=['DELETE'])
@login_required
def eliminar_anticipo_recibido(anticipo_id):
    """
    Eliminar (marcar como eliminado_global) un anticipo recibido.
    - admin_anticipos (nivel 6): puede eliminar cualquier anticipo (pendiente o consumido)
    - rol anticipos (nivel 4): solo puede eliminar anticipos pendientes
    REQUIERE motivo obligatorio en el body JSON
    """
    user_level = get_user_level()
    if user_level < 4:
        return jsonify(success=False, msg="No tenés permisos para eliminar anticipos recibidos"), 403

    # Obtener motivo del body
    data = request.get_json() or {}
    motivo = (data.get('motivo') or '').strip()

    if not motivo:
        return jsonify(success=False, msg="El motivo de eliminación es obligatorio"), 400

    try:
        conn = get_db_connection()
        cur = conn.cursor(dictionary=True)

        # Verificar que existe y obtener datos para auditoría
        cur.execute("SELECT * FROM anticipos_recibidos WHERE id = %s", (anticipo_id,))
        anticipo = cur.fetchone()

        if not anticipo:
            cur.close()
            conn.close()
            return jsonify(success=False, msg="Anticipo no encontrado"), 404

        # Validar permisos según estado
        if anticipo['estado'] == 'consumido' and user_level < 6:
            cur.close()
            conn.close()
            return jsonify(success=False, msg="Solo Admin Anticipos puede eliminar anticipos consumidos"), 403

        if anticipo['estado'] not in ['pendiente', 'consumido']:
            cur.close()
            conn.close()
            return jsonify(success=False, msg=f"No se puede eliminar un anticipo en estado '{anticipo['estado']}'"), 409

        usuario = session.get('username', 'sistema')

        # 1. Guardar en tabla anticipos_borrados ANTES de marcar como eliminado
        cur.execute("""
            INSERT INTO anticipos_borrados
            (anticipo_id, fecha_pago, fecha_evento, importe, divisa, tipo_cambio_fecha,
             cotizacion_divisa, cliente, numero_transaccion, medio_pago, medio_pago_id,
             observaciones, local, caja, turno, estado_original,
             motivo_eliminacion, deleted_by, deleted_at, created_by, created_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW(), %s, %s)
        """, (anticipo_id, anticipo['fecha_pago'], anticipo['fecha_evento'],
              anticipo['importe'], anticipo['divisa'], anticipo.get('tipo_cambio_fecha'),
              anticipo.get('cotizacion_divisa'), anticipo['cliente'],
              anticipo.get('numero_transaccion'), anticipo.get('medio_pago'),
              anticipo.get('medio_pago_id'), anticipo.get('observaciones'),
              anticipo['local'], anticipo.get('caja') or '-', anticipo.get('turno') or '-', anticipo['estado'],
              motivo, usuario, anticipo.get('created_by'), anticipo.get('created_at')))

        # 2. Marcar como eliminado en anticipos_recibidos
        cur.execute("""
            UPDATE anticipos_recibidos
            SET estado = 'eliminado_global',
                motivo_eliminacion = %s,
                deleted_by = %s,
                deleted_at = NOW(),
                updated_by = %s,
                updated_at = NOW()
            WHERE id = %s
        """, (motivo, usuario, usuario, anticipo_id))

        # 2b. Eliminar imagen vinculada a remesa del anticipo
        cur.execute("""
            UPDATE imagenes_adjuntos SET estado = 'deleted'
            WHERE entity_type = 'remesa_anticipo' AND entity_id IN (
                SELECT id FROM remesas_trns WHERE origen_anticipo_id = %s
            )
        """, (anticipo_id,))

        # 2c. Eliminar remesa vinculada si existe
        cur.execute("""
            DELETE FROM remesas_trns WHERE origen_anticipo_id = %s
        """, (anticipo_id,))
        remesa_eliminada = cur.rowcount > 0

        conn.commit()

        # 3. Registrar en auditoría
        from modules.tabla_auditoria import registrar_auditoria
        desc_extra = " (remesa vinculada eliminada)" if remesa_eliminada else ""
        registrar_auditoria(
            conn=conn,
            accion='UPDATE',
            tabla='anticipos_recibidos',
            registro_id=anticipo_id,
            datos_anteriores={'estado': anticipo['estado']},
            datos_nuevos={'estado': 'eliminado_global', 'motivo': motivo},
            descripcion=f"Anticipo eliminado: {anticipo['cliente']} - ${anticipo['importe']} - Motivo: {motivo}{desc_extra}"
        )

        cur.close()
        conn.close()

        return jsonify(success=True, msg="Anticipo eliminado correctamente")

    except Exception as e:
        print("❌ ERROR eliminar_anticipo_recibido:", e)
        import traceback
        traceback.print_exc()
        return jsonify(success=False, msg=str(e)), 500


# ───────────────────────────────────────────────────────────────────
# PARTE 2: CONSUMO DE ANTICIPOS EN CAJAS (cajeros)
# ───────────────────────────────────────────────────────────────────

@app.route('/api/anticipos/disponibles', methods=['GET'])
@login_required
def obtener_anticipos_disponibles():
    """
    Obtener anticipos disponibles para una caja específica.

    Un anticipo aparece si:
    1. Su local coincide con el local de la caja
    2. Su fecha_evento coincide con la fecha de la caja
    3. Su estado global es 'pendiente'
    4. NO existe un registro en anticipos_estados_caja para esta caja (ni eliminado ni consumido)

    Params:
    - local: local de la caja
    - caja: caja
    - fecha: fecha de operación
    - turno: turno (informativo, no afecta disponibilidad)
    """
    local = get_local_param()
    caja = request.args.get('caja', '').strip()
    fecha = request.args.get('fecha', '').strip()
    turno = request.args.get('turno', '').strip()

    if not (local and caja and fecha):
        return jsonify(success=True, disponibles=[])

    fecha_norm = _normalize_fecha(fecha)

    try:
        conn = get_db_connection()
        cur = conn.cursor(dictionary=True)

        # Obtener anticipos disponibles
        sql = """
            SELECT
                ar.id, ar.fecha_pago, ar.fecha_evento, ar.importe, ar.divisa,
                ar.cliente, ar.numero_transaccion,
                COALESCE(ma.nombre, ar.medio_pago, '-') AS medio_pago,
                ar.observaciones, ar.local, ar.created_by, ar.created_at,
                ia.gcs_path as adjunto_gcs_path,
                ia.original_name as adjunto_nombre
            FROM anticipos_recibidos ar
            LEFT JOIN medios_anticipos ma ON ar.medio_pago_id = ma.id
            LEFT JOIN imagenes_adjuntos ia ON (
                ia.entity_type = 'anticipo_recibido'
                AND ia.entity_id = ar.id
                AND ia.estado = 'active'
            )
            WHERE ar.local = %s
              AND ar.fecha_evento = %s
              AND ar.estado = 'pendiente'
              AND NOT EXISTS (
                  SELECT 1 FROM anticipos_estados_caja aec
                  WHERE aec.anticipo_id = ar.id
                    AND aec.local = %s
                    AND aec.caja = %s
                    AND aec.fecha = %s
              )
            ORDER BY ar.created_at ASC
        """

        cur.execute(sql, (local, fecha_norm, local, caja, fecha_norm))
        disponibles = cur.fetchall() or []

        # Convertir fechas a string para JSON
        for anticipo in disponibles:
            if anticipo.get('fecha_pago'):
                anticipo['fecha_pago'] = anticipo['fecha_pago'].isoformat() if hasattr(anticipo['fecha_pago'], 'isoformat') else str(anticipo['fecha_pago'])
            if anticipo.get('fecha_evento'):
                anticipo['fecha_evento'] = anticipo['fecha_evento'].isoformat() if hasattr(anticipo['fecha_evento'], 'isoformat') else str(anticipo['fecha_evento'])
            if anticipo.get('created_at'):
                anticipo['created_at'] = anticipo['created_at'].isoformat() if hasattr(anticipo['created_at'], 'isoformat') else str(anticipo['created_at'])

        cur.close()
        conn.close()

        return jsonify(success=True, disponibles=disponibles)

    except Exception as e:
        print("❌ ERROR obtener_anticipos_disponibles:", e)
        import traceback
        traceback.print_exc()
        return jsonify(success=False, msg=str(e)), 500


@app.route('/api/anticipos/consumir', methods=['POST'])
@login_required
@require_edit_ctx
def consumir_anticipo():
    """
    Consumir un anticipo en una caja específica.

    Body:
    {
        "local": "...",
        "caja": "...",
        "fecha": "...",
        "turno": "...",
        "anticipo_id": 123,
        "observaciones_consumo": "Cliente consumió en mesa 5"
    }
    """
    data = request.get_json() or {}
    anticipo_id = data.get('anticipo_id')

    if not anticipo_id:
        return jsonify(success=False, msg="anticipo_id requerido"), 400

    # Contexto validado por el decorador
    ctx = g.ctx
    local = ctx['local']
    caja = ctx['caja']
    fecha = _normalize_fecha(ctx['fecha'])
    turno = ctx['turno']
    usuario = session.get('username', 'sistema')

    observaciones_consumo = (data.get('observaciones_consumo') or '').strip() or None

    try:
        conn = get_db_connection()
        cur = conn.cursor(dictionary=True)

        # Verificar que el anticipo existe y está disponible
        cur.execute("""
            SELECT * FROM anticipos_recibidos
            WHERE id = %s AND estado = 'pendiente'
        """, (anticipo_id,))
        anticipo = cur.fetchone()

        if not anticipo:
            cur.close()
            conn.close()
            return jsonify(success=False, msg="Anticipo no encontrado o ya fue consumido"), 404

        # Verificar que corresponde al local y fecha
        if anticipo['local'] != local or str(anticipo['fecha_evento']) != str(fecha):
            cur.close()
            conn.close()
            return jsonify(success=False, msg="Este anticipo no corresponde a este local/fecha"), 400

        # Verificar que no fue ya procesado en esta caja
        cur.execute("""
            SELECT * FROM anticipos_estados_caja
            WHERE anticipo_id = %s AND local = %s AND caja = %s AND fecha = %s
        """, (anticipo_id, local, caja, fecha))

        if cur.fetchone():
            cur.close()
            conn.close()
            return jsonify(success=False, msg="Este anticipo ya fue procesado en esta caja"), 409

        # Calcular importe a consumir: si es divisa extranjera con cotización, usar equivalente en pesos
        importe_consumido = float(anticipo['importe'])
        if anticipo.get('divisa') != 'ARS' and anticipo.get('cotizacion_divisa'):
            importe_consumido = importe_consumido * float(anticipo['cotizacion_divisa'])

        # Registrar consumo en estados_caja
        cur.execute("""
            INSERT INTO anticipos_estados_caja
            (anticipo_id, local, caja, fecha, turno, estado, usuario,
             timestamp_accion, importe_consumido, observaciones_consumo)
            VALUES (%s, %s, %s, %s, %s, 'consumido', %s, NOW(), %s, %s)
        """, (anticipo_id, local, caja, fecha, turno, usuario,
              importe_consumido, observaciones_consumo))

        # Actualizar estado global del anticipo a 'consumido'
        cur.execute("""
            UPDATE anticipos_recibidos
            SET estado = 'consumido',
                updated_by = %s,
                updated_at = NOW()
            WHERE id = %s
        """, (usuario, anticipo_id))

        conn.commit()

        # Preparar mensaje descriptivo
        divisa = anticipo.get('divisa', 'ARS')
        if divisa != 'ARS' and anticipo.get('cotizacion_divisa'):
            msg_monto = f"{divisa} {anticipo['importe']} (${importe_consumido:,.2f})"
        else:
            msg_monto = f"${importe_consumido:,.2f}"

        # Registrar en auditoría
        from modules.tabla_auditoria import registrar_auditoria
        registrar_auditoria(
            conn=conn,
            accion='UPDATE',
            tabla='anticipos_recibidos',
            registro_id=anticipo_id,
            datos_anteriores={'estado': 'pendiente'},
            datos_nuevos={'estado': 'consumido', 'caja': caja, 'turno': turno},
            descripcion=f"Anticipo consumido en caja {caja}: {anticipo['cliente']} - {msg_monto}",
            contexto_override={'local': local, 'caja': caja, 'fecha': fecha, 'turno': turno}
        )

        cur.close()
        conn.close()

        return jsonify(success=True, msg=f"Anticipo consumido correctamente ({msg_monto})")

    except Exception as e:
        import traceback
        import logging
        logger = logging.getLogger('app')
        logger.error(f"❌ ERROR consumir_anticipo: {e}")
        logger.error(traceback.format_exc())
        print("❌ ERROR consumir_anticipo:", e)
        traceback.print_exc()
        return jsonify(success=False, msg=f"Error interno: {str(e)}"), 500


# ENDPOINT ELIMINADO: Ya no se permite marcar anticipos como "no vino a esta caja"
# Los anticipos sin consumir simplemente quedarán pendientes y bloquearán el cierre del local


@app.route('/api/anticipos/desconsumir', methods=['POST'])
@login_required
@require_edit_ctx
def desconsumir_anticipo():
    """
    Desconsumir un anticipo que fue consumido por error.
    Solo permitido si la caja está abierta (cajero) o el local está abierto (encargado).

    Body:
    {
        "local": "...",
        "caja": "...",
        "fecha": "...",
        "turno": "...",
        "anticipo_id": 123
    }
    """
    data = request.get_json() or {}
    anticipo_id = data.get('anticipo_id')

    if not anticipo_id:
        return jsonify(success=False, msg="anticipo_id requerido"), 400

    # Contexto validado por el decorador
    ctx = g.ctx
    local = ctx['local']
    caja = ctx['caja']
    fecha = _normalize_fecha(ctx['fecha'])
    turno = ctx['turno']
    usuario = session.get('username', 'sistema')

    try:
        conn = get_db_connection()
        cur = conn.cursor(dictionary=True)

        # Verificar que el anticipo existe y está consumido
        cur.execute("""
            SELECT * FROM anticipos_recibidos
            WHERE id = %s AND estado = 'consumido'
        """, (anticipo_id,))
        anticipo = cur.fetchone()

        if not anticipo:
            cur.close()
            conn.close()
            return jsonify(success=False, msg="Anticipo no encontrado o no está consumido"), 404

        # Verificar que fue consumido en ESTA caja
        cur.execute("""
            SELECT * FROM anticipos_estados_caja
            WHERE anticipo_id = %s
              AND local = %s
              AND caja = %s
              AND fecha = %s
              AND estado = 'consumido'
        """, (anticipo_id, local, caja, fecha))

        registro_consumo = cur.fetchone()

        if not registro_consumo:
            cur.close()
            conn.close()
            return jsonify(success=False, msg="Este anticipo no fue consumido en esta caja"), 404

        # Eliminar el registro de consumo en estados_caja
        cur.execute("""
            DELETE FROM anticipos_estados_caja
            WHERE anticipo_id = %s
              AND local = %s
              AND caja = %s
              AND fecha = %s
              AND estado = 'consumido'
        """, (anticipo_id, local, caja, fecha))

        # Volver el anticipo a estado 'pendiente'
        cur.execute("""
            UPDATE anticipos_recibidos
            SET estado = 'pendiente',
                updated_by = %s,
                updated_at = NOW()
            WHERE id = %s
        """, (usuario, anticipo_id))

        conn.commit()

        # Registrar en auditoría
        from modules.tabla_auditoria import registrar_auditoria
        registrar_auditoria(
            conn=conn,
            accion='UPDATE',
            tabla='anticipos_recibidos',
            registro_id=anticipo_id,
            datos_anteriores={'estado': 'consumido'},
            datos_nuevos={'estado': 'pendiente'},
            descripcion=f"Anticipo desconsumido de caja {caja}: {anticipo['cliente']} - ${anticipo['importe']}",
            contexto_override={'local': local, 'caja': caja, 'fecha': fecha, 'turno': turno}
        )

        cur.close()
        conn.close()

        return jsonify(success=True, msg=f"Anticipo desconsumido correctamente. Vuelve a estar disponible.")

    except Exception as e:
        import traceback
        import logging
        logger = logging.getLogger('app')
        logger.error(f"❌ ERROR desconsumir_anticipo: {e}")
        logger.error(traceback.format_exc())
        print("❌ ERROR desconsumir_anticipo:", e)
        traceback.print_exc()
        return jsonify(success=False, msg=f"Error interno: {str(e)}"), 500


@app.route('/api/anticipos/consumidos_en_caja', methods=['GET'])
@login_required
def obtener_anticipos_consumidos_en_caja():
    """
    Obtener anticipos que fueron consumidos en una caja específica.
    Útil para mostrar en el resumen de la caja.

    Params:
    - local
    - caja
    - fecha
    - turno
    """
    local = get_local_param()
    caja = request.args.get('caja', '').strip()
    fecha = request.args.get('fecha', '').strip()
    turno = request.args.get('turno', '').strip()

    if not (local and caja and fecha and turno):
        return jsonify(success=True, consumidos=[])

    fecha_norm = _normalize_fecha(fecha)

    try:
        conn = get_db_connection()
        cur = conn.cursor(dictionary=True)

        sql = """
            SELECT
                aec.id, aec.anticipo_id, aec.timestamp_accion,
                aec.importe_consumido, aec.observaciones_consumo,
                ar.cliente, ar.numero_transaccion,
                COALESCE(ma.nombre, ar.medio_pago, '-') AS medio_pago,
                ar.fecha_pago, ar.observaciones as observaciones_anticipo,
                ar.divisa, ar.importe, ar.cotizacion_divisa, ar.created_by
            FROM anticipos_estados_caja aec
            JOIN anticipos_recibidos ar ON ar.id = aec.anticipo_id
            LEFT JOIN medios_anticipos ma ON ar.medio_pago_id = ma.id
            WHERE aec.local = %s
              AND aec.caja = %s
              AND aec.fecha = %s
              AND aec.turno = %s
              AND aec.estado = 'consumido'
            ORDER BY aec.timestamp_accion ASC
        """

        cur.execute(sql, (local, caja, fecha_norm, turno))
        consumidos = cur.fetchall() or []

        # Convertir fechas a string para JSON
        for anticipo in consumidos:
            if anticipo.get('fecha_pago'):
                anticipo['fecha_pago'] = anticipo['fecha_pago'].isoformat() if hasattr(anticipo['fecha_pago'], 'isoformat') else str(anticipo['fecha_pago'])
            if anticipo.get('timestamp_accion'):
                anticipo['timestamp_accion'] = anticipo['timestamp_accion'].isoformat() if hasattr(anticipo['timestamp_accion'], 'isoformat') else str(anticipo['timestamp_accion'])

        cur.close()
        conn.close()

        return jsonify(success=True, consumidos=consumidos)

    except Exception as e:
        print("❌ ERROR obtener_anticipos_consumidos_en_caja:", e)
        import traceback
        traceback.print_exc()
        return jsonify(success=False, msg=str(e)), 500


@app.route('/api/anticipos/efectivo_recibidos', methods=['GET'])
@login_required
def obtener_anticipos_efectivo_recibidos():
    """
    Obtener anticipos en efectivo recibidos en una caja/turno específico.
    Sirve para alertar al usuario que debe cargar remesas con esos montos.

    Params:
    - local
    - caja
    - fecha (fecha_pago)
    - turno

    Returns:
    {
        "success": true,
        "anticipos": [...],
        "total": 12345.67  # Total en ARS (incluyendo conversión de USD)
    }
    """
    local = get_local_param()
    caja = request.args.get('caja', '').strip()
    fecha = request.args.get('fecha', '').strip()
    turno = request.args.get('turno', 'UNI').strip().upper()

    if not (local and caja and fecha):
        return jsonify(success=False, msg="Local, caja y fecha son requeridos"), 400

    fecha_norm = _normalize_fecha(fecha)
    if not fecha_norm:
        return jsonify(success=False, msg="Formato de fecha inválido"), 400

    try:
        conn = get_db_connection()
        cur = conn.cursor(dictionary=True)

        # Buscar anticipos en efectivo recibidos en esta caja/turno/fecha
        cur.execute("""
            SELECT
                ar.id,
                ar.cliente,
                ar.importe,
                ar.divisa,
                ar.cotizacion_divisa,
                ma.nombre as medio_pago,
                CASE
                    WHEN ar.divisa = 'USD' AND ar.cotizacion_divisa IS NOT NULL
                    THEN ar.importe * ar.cotizacion_divisa
                    WHEN ar.divisa = 'ARS' OR ar.divisa IS NULL
                    THEN ar.importe
                    ELSE ar.importe
                END as importe_ars
            FROM anticipos_recibidos ar
            INNER JOIN medios_anticipos ma ON ar.medio_pago_id = ma.id
            WHERE DATE(ar.fecha_pago) = %s
              AND ar.local = %s
              AND ar.caja = %s
              AND (ar.turno = %s OR ar.turno IS NULL)
              AND ma.es_efectivo = 1
              AND ar.estado != 'eliminado_global'
            ORDER BY ar.created_at DESC
        """, (fecha_norm, local, caja, turno))

        anticipos = cur.fetchall() or []

        # Calcular total
        total = sum(float(a['importe_ars']) for a in anticipos)

        cur.close()
        conn.close()

        return jsonify(
            success=True,
            anticipos=anticipos,
            total=total
        )

    except Exception as e:
        print(f"❌ Error en /api/anticipos/efectivo_recibidos: {e}")
        import traceback
        traceback.print_exc()
        return jsonify(success=False, msg=f"Error: {str(e)}"), 500


@app.route('/api/anticipos/validar_cierre_local', methods=['GET'])
@login_required
def validar_cierre_local_anticipos():
    """
    Validar si quedan anticipos sin consumir antes de cerrar el local.

    Params:
    - local
    - fecha

    Returns:
    {
        "puede_cerrar": true/false,
        "anticipos_pendientes": [...],  # Si hay anticipos sin consumir
        "msg": "..."
    }
    """
    local = get_local_param()
    fecha = request.args.get('fecha', '').strip()

    if not (local and fecha):
        return jsonify(success=False, msg="Local y fecha requeridos"), 400

    fecha_norm = _normalize_fecha(fecha)

    try:
        conn = get_db_connection()
        cur = conn.cursor(dictionary=True)

        # Buscar anticipos que:
        # 1. Corresponden al local y fecha_evento
        # 2. Estado global es 'pendiente'
        # 3. NO fueron consumidos NI eliminados de TODAS las cajas
        sql = """
            SELECT
                ar.id, ar.cliente, ar.importe, ar.numero_transaccion,
                ar.observaciones
            FROM anticipos_recibidos ar
            WHERE ar.local = %s
              AND ar.fecha_evento = %s
              AND ar.estado = 'pendiente'
        """

        cur.execute(sql, (local, fecha_norm))
        anticipos_pendientes = cur.fetchall() or []

        cur.close()
        conn.close()

        if anticipos_pendientes:
            return jsonify(
                success=True,
                puede_cerrar=False,
                anticipos_pendientes=anticipos_pendientes,
                msg=f"Hay {len(anticipos_pendientes)} anticipo(s) sin consumir. No se puede cerrar el local."
            )
        else:
            return jsonify(
                success=True,
                puede_cerrar=True,
                anticipos_pendientes=[],
                msg="No hay anticipos pendientes. Se puede cerrar el local."
            )

    except Exception as e:
        print("❌ ERROR validar_cierre_local_anticipos:", e)
        import traceback
        traceback.print_exc()
        return jsonify(success=False, msg=str(e)), 500


# ═══════════════════════════════════════════════════════════════════
# FIN NUEVO SISTEMA DE ANTICIPOS RECIBIDOS
# ═══════════════════════════════════════════════════════════════════


# ─────────────────────────────────────────
# VENTA SISTEMA (única por fecha/caja/local)
# ─────────────────────────────────────────

# ─────────────────────────────────────
# Helpers comunes (si ya existen, usá los tuyos)
# ─────────────────────────────────────
from datetime import datetime

def _normalize_fecha_str(s):
    if not s:
        return None
    if isinstance(s, datetime):
        return s.strftime("%Y-%m-%d")
    if hasattr(s, 'strftime'):
        return s.strftime("%Y-%m-%d")
    if isinstance(s, str):
        try:
            return datetime.strptime(s, "%Y-%m-%d").strftime("%Y-%m-%d")
        except ValueError:
            return s
    return None

def _get_turno_from_request(data):
    # Acepta por body o por querystring; default 'UNI' si faltara
    return (data.get('turno')
            or request.args.get('turno')
            or 'UNI')

# ─────────────────────────────────────
# VENTA SISTEMA (única por fecha/caja/turno/local)
# ─────────────────────────────────────

# ─────────────────────────────────────
# VENTAS BASE
# ─────────────────────────────────────

@app.route('/ventas_base', methods=['POST', 'PUT', 'DELETE'])
@login_required
def ventas_base():
    """
    POST   -> Crea la base si NO existe para (local,caja,fecha,turno).
              body: { fecha, caja, turno, venta_total_sistema }  (acepta 'venta_total' como alias)
    PUT    -> Actualiza la base existente (solo venta_total_sistema).
              body: { fecha, caja, turno, venta_total_sistema }  (acepta 'venta_total' como alias)
    DELETE -> Borra la base.
              body: { fecha, caja, turno }
    """
    from modules.tabla_auditoria import registrar_auditoria, obtener_registro_anterior

    data   = request.get_json() or {}
    # Para auditores: usar local del body o del request, sino usar get_local_param()
    local  = data.get('local') or get_local_param()
    user   = session.get('username')

    if not local or not user:
        return jsonify(success=False, msg="Faltan datos de sesión (usuario/local)."), 401

    fecha = data.get('fecha')
    caja  = data.get('caja')
    turno = _get_turno_from_request(data)

    if not fecha or not caja or not turno:
        return jsonify(success=False, msg="Faltan parámetros (fecha/caja/turno)."), 400

    # normalizamos fecha para todas las comparaciones
    nfecha = _normalize_fecha(fecha)

    conn = get_db_connection()
    cur  = conn.cursor(dictionary=True)

    try:
        # Permisos por rol/estado
        if not can_edit(conn, local, caja, turno, nfecha, get_user_level()):
            return jsonify(success=False, msg="No permitido (caja/local cerrados para tu rol)"), 409

        # Resolvemos monto (acepta venta_total_sistema o venta_total)
        vts = data.get('venta_total_sistema')
        if vts is None:
            vts = data.get('venta_total')
        try:
            vts = float(str(vts or 0).replace('.', '').replace(',', '.'))
        except Exception:
            vts = 0.0

        if request.method == 'POST':
            # ¿existe ya una base para ese turno?
            cur.execute("""
                SELECT id
                  FROM ventas_trns
                 WHERE local=%s AND caja=%s AND DATE(fecha)=%s AND turno=%s
                 LIMIT 1
            """, (local, caja, nfecha, turno))
            row = cur.fetchone()
            if row:
                return jsonify(success=False, msg="Ya existe una venta para esa fecha/caja/turno."), 409

            cur2 = conn.cursor()
            cur2.execute("""
                INSERT INTO ventas_trns (usuario, local, caja, turno, fecha, venta_total_sistema, estado, fecha_carga)
                VALUES (%s, %s, %s, %s, %s, %s, %s, NOW())
            """, (user, local, caja, turno, nfecha, vts, "revision"))
            nuevo_id = cur2.lastrowid
            cur2.close()
            conn.commit()

            # AUDITORÍA: Registrar INSERT
            registrar_auditoria(
                conn=conn,
                accion='INSERT',
                tabla='ventas_trns',
                registro_id=nuevo_id,
                datos_nuevos={
                    'usuario': user,
                    'local': local,
                    'caja': caja,
                    'turno': turno,
                    'fecha': str(nfecha),
                    'venta_total_sistema': vts,
                    'estado': 'revision'
                },
                descripcion=f"Nueva venta Z creada - Monto: ${vts:,.2f}",
                contexto_override={
                    'local': local,
                    'caja': caja,
                    'fecha_operacion': str(nfecha),
                    'turno': turno
                }
            )

            return jsonify(success=True)

        if request.method == 'PUT':
            cur.execute("""
                SELECT id
                  FROM ventas_trns
                 WHERE local=%s AND caja=%s AND DATE(fecha)=%s AND turno=%s
                 LIMIT 1
            """, (local, caja, nfecha, turno))
            row = cur.fetchone()
            if not row:
                return jsonify(success=False, msg="No existe base para esa fecha/caja/turno."), 404

            # AUDITORÍA: Capturar estado anterior
            datos_anteriores = obtener_registro_anterior(conn, 'ventas_trns', row['id'])

            cur2 = conn.cursor()
            cur2.execute("""
                UPDATE ventas_trns
                   SET venta_total_sistema=%s, usuario=%s
                 WHERE id=%s
            """, (vts, user, row['id']))
            cur2.close()
            conn.commit()

            # AUDITORÍA: Registrar UPDATE
            registrar_auditoria(
                conn=conn,
                accion='UPDATE',
                tabla='ventas_trns',
                registro_id=row['id'],
                datos_anteriores=datos_anteriores,
                datos_nuevos={
                    'venta_total_sistema': vts,
                    'usuario': user
                },
                descripcion=f"Venta Z actualizada - Monto anterior: ${datos_anteriores.get('venta_total_sistema', 0):,.2f} → Nuevo: ${vts:,.2f}",
                contexto_override={
                    'local': local,
                    'caja': caja,
                    'fecha_operacion': str(nfecha),
                    'turno': turno
                }
            )

            return jsonify(success=True)

        # DELETE
        # AUDITORÍA: Capturar estado antes de borrar
        cur.execute("""
            SELECT * FROM ventas_trns
             WHERE local=%s AND caja=%s AND DATE(fecha)=%s AND turno=%s
             LIMIT 1
        """, (local, caja, nfecha, turno))
        registro_a_borrar = cur.fetchone()

        cur.execute("""
            DELETE FROM ventas_trns
             WHERE local=%s AND caja=%s AND DATE(fecha)=%s AND turno=%s
        """, (local, caja, nfecha, turno))
        conn.commit()

        # AUDITORÍA: Registrar DELETE
        if registro_a_borrar:
            registrar_auditoria(
                conn=conn,
                accion='DELETE',
                tabla='ventas_trns',
                registro_id=registro_a_borrar.get('id'),
                datos_anteriores=registro_a_borrar,
                descripcion=f"Venta Z eliminada - Monto: ${registro_a_borrar.get('venta_total_sistema', 0):,.2f}",
                contexto_override={
                    'local': local,
                    'caja': caja,
                    'fecha_operacion': str(nfecha),
                    'turno': turno
                }
            )

        return jsonify(success=True)

    except Exception as e:
        conn.rollback()
        return jsonify(success=False, msg=str(e)), 500
    finally:
        cur.close()
        conn.close()


@app.route('/ventas_cargadas')
@login_required
@with_read_scope('t')
def ventas_cargadas():
    """
    GET -> Devuelve la BASE (única) de la fecha/caja/turno/local.
    resp: { success:true, datos:[ { id, fecha:'YYYY-MM-DD', caja, turno, venta_total:<decimal> } ] }
    """
    local = get_local_param()  # Nivel 3 puede filtrar por cualquier local
    fecha = request.args.get('fecha')
    caja  = request.args.get('caja')
    turno = request.args.get('turno') or 'UNI'

    if not local or not fecha or not caja or not turno:
        return jsonify(success=False, msg="Faltan parámetros"), 400

    try:
        nfecha = _normalize_fecha(fecha)
        conn = get_db_connection()
        cur  = conn.cursor(dictionary=True)
        cur.execute(f"""
            SELECT
              t.id,
              DATE_FORMAT(t.fecha,'%Y-%m-%d') AS fecha,
              t.caja,
              t.turno,
              t.venta_total_sistema AS venta_total
            FROM ventas_trns t
            WHERE t.local=%s
              AND t.caja=%s
              AND t.turno=%s
              AND DATE(t.fecha)=%s
              {g.read_scope}  -- L2: sólo cajas cerradas; L3: sólo locales cerrados
            LIMIT 1
        """, (local, caja, turno, nfecha))
        datos = cur.fetchall()
        cur.close(); conn.close()
        return jsonify(success=True, datos=datos)
    except Exception as e:
        return jsonify(success=False, msg=str(e)), 500


# ─────────────────────────────────────
# _______________FACTURAS Z, A, B, CC__________________
# ─────────────────────────────────────
# ===================== BLOQUE FACTURAS (pegar completo en app.py) =====================
# Requisitos previos existentes en tu app.py:
# - from flask import request, jsonify, session, current_app
# - import mysql.connector
# - get_db_connection()
# - login_required, page_access_required
# - get_user_level()
# - can_edit(conn, local, caja, turno, fecha, user_level)  # firma existente en tu app
# - (opcional) is_local_closed / is_box_closed que ya usa can_edit internamente

import unicodedata

# ---------- Helpers locales del módulo Facturas (no rompen nada del resto) ----------

def _f_strip_accents(s: str) -> str:
    if not isinstance(s, str):
        return s
    return ''.join(c for c in unicodedata.normalize('NFKD', s) if not unicodedata.combining(c))

def _f_norm_turno_for_can_edit(t: str) -> str:
    """
    Normaliza el turno SOLO para el chequeo de permisos:
    - Saca tildes (día -> dia)
    - Recorta espacios
    - Mapea a valores esperados por tu can_edit
    Nota: NO cambia lo que insertamos en DB (ahí guardamos el turno tal cual venga).
    """
    if not t:
        return t
    t0 = _f_strip_accents(str(t)).strip()
    tl = t0.lower()
    if tl in ("uni", "turno uni", "turno unico", "turno unico/uni"):
        return "UNI"
    if tl in ("turno dia", "dia"):
        return "Turno dia"
    if tl in ("turno noche", "noche"):
        return "Turno noche"
    # fallback: devolver sin acentos
    return t0

def _f_norm(x):
    if x is None:
        return ""
    return str(x).strip()

def _f_get_json():
    try:
        if request.is_json:
            return request.get_json(force=True, silent=True) or {}
        # fallback para forms
        return dict(request.form) if request.form else {}
    except Exception:
        return {}

def _f_parse_monto(v) -> float:
    """
    Acepta '50.000,25' o '50000.25' y devuelve float. Vacío => 0.
    """
    if v is None:
        return 0.0
    s = str(v).strip()
    if not s:
        return 0.0
    # limpiar símbolos
    s = s.replace(" ", "").replace("$", "")
    # detectar último separador decimal (coma o punto)
    last_comma = s.rfind(",")
    last_dot   = s.rfind(".")
    last_sep   = max(last_comma, last_dot)
    if last_sep >= 0:
        int_part = s[:last_sep].replace(".", "").replace(",", "")
        frac     = s[last_sep+1:].replace(".", "").replace(",", "")
        s = f"{int_part}.{frac}" if frac else int_part
    else:
        s = s.replace(".", "").replace(",", "")
    try:
        n = float(s)
        if not (n == n and n != float("inf") and n != float("-inf")):
            return 0.0
        return n
    except Exception:
        return 0.0

def _f_ctx_from_request():
    body = request.get_json(silent=True) or {}
    local = (
        request.args.get("local")
        or body.get("local")
        or (request.form.get("local") if request.form else None)
        # fallbacks de sesión habituales en tu app:
        or (session.get("local") if session else None)
        or (session.get("Local") if session else None)
        or (session.get("user_local") if session else None)
        or (session.get("local_name") if session else None)
        # fallback por header opcional (si alguna vista lo manda):
        or request.headers.get("X-Local")
        or ""
    )
    caja  = request.args.get("caja")  or body.get("caja")  or (request.form.get("caja")  if request.form else None)  or ""
    fecha = request.args.get("fecha") or body.get("fecha") or (request.form.get("fecha") if request.form else None) or ""
    turno = request.args.get("turno") or body.get("turno") or (request.form.get("turno") if request.form else None) or ""

    ctx = {
        "local": (str(local).strip() if local else ""),
        "caja":  (str(caja).strip()  if caja  else ""),
        "fecha": (str(fecha).strip() if fecha else ""),
        "turno": (str(turno).strip() if turno else ""),
    }
    ctx["turno_canedit"] = _f_norm_turno_for_can_edit(ctx["turno"])
    return ctx


def _f_level_int() -> int:
    try:
        return int(get_user_level())
    except Exception:
        return 1

def _f_is_box_closed(conn, ctx) -> bool:
    """
    Verifica si la caja está cerrada para el contexto dado.
    Retorna True si la caja está cerrada (estado=0), False en caso contrario.
    """
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT estado FROM cajas_estado
                WHERE local=%s AND caja=%s AND LOWER(turno)=LOWER(%s) AND DATE(fecha_operacion)=%s
                  AND id = (
                    SELECT MAX(id) FROM cajas_estado
                    WHERE local=%s AND caja=%s AND LOWER(turno)=LOWER(%s) AND DATE(fecha_operacion)=%s
                  )
                """,
                (ctx["local"], ctx["caja"], ctx["turno"], ctx["fecha"],
                 ctx["local"], ctx["caja"], ctx["turno"], ctx["fecha"])
            )
            row = cur.fetchone()
            return row and row[0] == 0
    except Exception:
        return False

def _f_is_local_closed(conn, ctx) -> bool:
    """
    Verifica si el local está cerrado para el contexto dado.
    Retorna True si el local está cerrado (estado=0), False en caso contrario.
    """
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT estado FROM cierres_locales
                WHERE local=%s AND DATE(fecha)=%s
                """,
                (ctx["local"], ctx["fecha"])
            )
            row = cur.fetchone()
            return row and row[0] == 0
    except Exception:
        return False

def _f_is_local_auditado(conn, ctx) -> bool:
    """
    Verifica si el local está auditado para el contexto dado.
    Retorna True si el local está auditado, False en caso contrario.
    """
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id FROM locales_auditados
                WHERE local=%s AND DATE(fecha)=%s
                """,
                (ctx["local"], ctx["fecha"])
            )
            row = cur.fetchone()
            return row is not None
    except Exception:
        return False

def _f_safe_can_edit(conn, ctx) -> bool:
    """
    Verifica si el usuario puede editar basándose en su nivel y el estado de caja/local:
    - Nivel 1 (cajero): puede editar solo si la caja NO está cerrada
    - Nivel 2 (encargado): puede editar solo si el local NO está cerrado
    - Nivel 3 (auditor): puede editar solo si el local está cerrado pero NO auditado
    - NADIE puede editar si el local está auditado
    """
    lvl = _f_level_int()

    # Si el local está auditado, NADIE puede editar (inmutable)
    if _f_is_local_auditado(conn, ctx):
        return False

    # Nivel 1 (cajero): no puede editar si la caja está cerrada
    if lvl == 1:
        return not _f_is_box_closed(conn, ctx)

    # Nivel 2 (encargado): no puede editar si el local está cerrado
    if lvl == 2:
        return not _f_is_local_closed(conn, ctx)

    # Nivel 3+ (auditor): puede editar solo si el local está cerrado
    if lvl >= 3:
        return _f_is_local_closed(conn, ctx)

    return False

def _f_check_can_edit_or_409(conn, ctx):
    """
    Devuelve (True, ()) si puede editar; si no, (False, (respuesta_json_409)).
    """
    # Verificar si está auditado primero (bloquea a todos)
    if _f_is_local_auditado(conn, ctx):
        return False, (jsonify(success=False, msg="No puede editar: el local está auditado (inmutable)"), 409)

    allowed = _f_safe_can_edit(conn, ctx)
    if not allowed:
        lvl = _f_level_int()
        if lvl == 1:
            msg = "No puede editar: la caja está cerrada"
        elif lvl == 2:
            msg = "No puede editar: el local está cerrado"
        elif lvl >= 3:
            msg = MSG_LOCAL_ABIERTO
        else:
            msg = "No permitido para tu rol/estado"
        return False, (jsonify(success=False, msg=msg), 409)
    return True, ()

# ---------- ENDPOINTS FACTURAS ----------

@app.post("/facturas")
@login_required
@page_access_required("index")
def facturas_create():
    """
    Crea una factura (Z/A/B/CC) en facturas_trns.
    Body JSON: { tipo, punto_venta, nro_factura, comentario?, monto, estado? }
    Requiere local/caja/fecha/turno + can_edit ok.
    """
    from modules.tabla_auditoria import registrar_auditoria

    ctx = _f_ctx_from_request()
    if not all([ctx["local"], ctx["caja"], ctx["fecha"], ctx["turno"]]):
        return jsonify(success=False, msg="falta local/caja/fecha/turno"), 400

    data = _f_get_json()
    tipo        = _f_norm(data.get("tipo")).upper()
    punto_venta = _f_norm(data.get("punto_venta"))
    nro_factura = _f_norm(data.get("nro_factura"))
    comentario  = _f_norm(data.get("comentario") or "")
    monto       = _f_parse_monto(data.get("monto"))
    estado      = _f_norm(data.get("estado") or "ok")
    usuario     = session.get("username") or "system"

    if tipo not in {"Z", "A", "B", "CC"}:
        return jsonify(success=False, msg="tipo inválido (Z|A|B|CC)"), 400
    if not punto_venta or not nro_factura or not (monto > 0):
        return jsonify(success=False, msg="Faltan/invalidos: punto_venta / nro_factura / monto"), 400

    conn = get_db_connection()
    try:
        ok, resp = _f_check_can_edit_or_409(conn, ctx)
        if not ok:
            return resp

        with conn.cursor() as cur:
            try:
                cur.execute(
                    """
                    INSERT INTO facturas_trns
                      (local, caja, turno, fecha, tipo, punto_venta, nro_factura, comentario, monto, estado, usuario, update_by)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        ctx["local"], ctx["caja"], ctx["turno"], ctx["fecha"],
                        tipo, punto_venta, nro_factura, comentario, monto, estado, usuario, usuario
                    ),
                )
                conn.commit()
                new_id = cur.lastrowid
            except mysql.connector.IntegrityError:
                return jsonify(success=False, msg="Factura duplicada para ese contexto"), 409

        # AUDITORÍA: Registrar INSERT
        registrar_auditoria(
            conn=conn,
            accion='INSERT',
            tabla='facturas_trns',
            registro_id=new_id,
            datos_nuevos={
                'tipo': tipo,
                'punto_venta': punto_venta,
                'nro_factura': nro_factura,
                'comentario': comentario,
                'monto': monto,
                'estado': estado,
                'usuario': usuario
            },
            descripcion=f"Nueva factura {tipo} creada - PV: {punto_venta} / Nro: {nro_factura} / Monto: ${monto:,.2f}",
            contexto_override={
                'local': ctx["local"],
                'caja': ctx["caja"],
                'fecha_operacion': str(ctx["fecha"]),
                'turno': ctx["turno"]
            }
        )

        with conn.cursor(dictionary=True) as cur2:
            cur2.execute(
                """
                SELECT id, local, caja, turno, fecha, tipo, punto_venta, nro_factura, comentario, monto, estado,
                       usuario, created_at, updated_at, update_by
                  FROM facturas_trns
                 WHERE id=%s
                """,
                (new_id,),
            )
            row = cur2.fetchone()
        return jsonify(success=True, item=row), 201
    finally:
        try:
            conn.close()
        except Exception:
            pass


@app.get("/facturas_cargadas")
@login_required
@page_access_required("index")
@with_read_scope('f')
def facturas_cargadas():
    """
    Lista facturas de la fecha/caja/turno actuales (o filtros por query).
    Query: ?fecha=YYYY-MM-DD&caja=Caja%201&turno=Turno%20d%C3%ADa&tipo=Z|A|B|CC

    Control de visibilidad por rol:
    - Cajero (lvl 1): ve todo (sin restricción de estado)
    - Encargado (lvl 2): solo cajas cerradas
    - Auditor (lvl 3): solo locales cerrados
    """
    ctx = _f_ctx_from_request()
    if not ctx["fecha"] or not ctx["caja"]:
        return jsonify(success=True, datos=[])

    tipo = _f_norm(request.args.get("tipo") or (request.get_json(silent=True) or {}).get("tipo"))

    sql = [
        """
        SELECT f.id, f.local, f.caja, f.turno, f.fecha, f.tipo, f.punto_venta, f.nro_factura, f.comentario, f.monto, f.estado,
               f.usuario, f.created_at, f.updated_at, f.update_by
          FROM facturas_trns f
         WHERE f.local=%s AND f.caja=%s AND f.fecha=%s
        """
    ]
    args = [ctx["local"], ctx["caja"], ctx["fecha"]]

    if ctx["turno"]:
        sql.append("AND f.turno=%s")
        args.append(ctx["turno"])

    if tipo:
        sql.append("AND f.tipo=%s")
        args.append(tipo.upper())

    # Agregar filtro de visibilidad por rol
    sql.append(g.read_scope)

    sql.append("ORDER BY f.created_at ASC")
    query = " ".join(sql)

    conn = get_db_connection()
    try:
        with conn.cursor(dictionary=True) as cur:
            cur.execute(query, tuple(args))
            rows = cur.fetchall()
        return jsonify(success=True, datos=rows)
    finally:
        try:
            conn.close()
        except Exception:
            pass


@app.put("/facturas/<int:fid>")
@login_required
@page_access_required("index")
def facturas_update(fid: int):
    """
    Actualiza PV / nro_factura / comentario / monto / tipo / estado.
    Body JSON: cualquier subset de {tipo, punto_venta, nro_factura, comentario, monto, estado}
    Requiere can_edit ok para el contexto de esa factura.
    """
    from modules.tabla_auditoria import registrar_auditoria, obtener_registro_anterior

    # 1) Traer la fila para conocer su contexto original
    conn = get_db_connection()
    try:
        with conn.cursor(dictionary=True) as cur:
            cur.execute(
                "SELECT id, local, caja, turno, fecha FROM facturas_trns WHERE id=%s",
                (fid,)
            )
            base = cur.fetchone()
            if not base:
                return jsonify(success=False, msg="No encontrado"), 404

        # AUDITORÍA: Capturar estado anterior
        datos_anteriores = obtener_registro_anterior(conn, 'facturas_trns', fid)

        # 2) chequear permisos con el contexto de la fila (usamos turno normalizado solo para permiso)
        ctx = {
            "local": base["local"],
            "caja":  base["caja"],
            "fecha": str(base["fecha"]),
            "turno": base["turno"],
            "turno_canedit": _f_norm_turno_for_can_edit(base["turno"]),
        }
        ok, resp = _f_check_can_edit_or_409(conn, ctx)
        if not ok:
            return resp

        # 3) aplicar cambios
        data = _f_get_json()
        sets = []
        args = []
        datos_nuevos = {}

        if "tipo" in data and _f_norm(data.get("tipo")):
            sets.append("tipo=%s")
            val = _f_norm(data["tipo"]).upper()
            args.append(val)
            datos_nuevos['tipo'] = val
        if "punto_venta" in data and _f_norm(data.get("punto_venta")):
            sets.append("punto_venta=%s")
            val = _f_norm(data["punto_venta"])
            args.append(val)
            datos_nuevos['punto_venta'] = val
        if "nro_factura" in data and _f_norm(data.get("nro_factura")):
            sets.append("nro_factura=%s")
            val = _f_norm(data["nro_factura"])
            args.append(val)
            datos_nuevos['nro_factura'] = val
        if "comentario" in data:
            sets.append("comentario=%s")
            val = _f_norm(data.get("comentario") or "")
            args.append(val)
            datos_nuevos['comentario'] = val
        if "monto" in data:
            sets.append("monto=%s")
            val = _f_parse_monto(data.get("monto"))
            args.append(val)
            datos_nuevos['monto'] = val
        if "estado" in data and _f_norm(data.get("estado")):
            sets.append("estado=%s")
            val = _f_norm(data["estado"])
            args.append(val)
            datos_nuevos['estado'] = val

        usuario = session.get("username") or "system"
        sets.append("update_by=%s")
        args.append(usuario)
        datos_nuevos['update_by'] = usuario

        if len(sets) == 1:  # solo update_by => sin cambios de negocio
            return jsonify(success=True, msg="Sin cambios")

        args.append(fid)

        with conn.cursor() as cur2:
            cur2.execute(f"UPDATE facturas_trns SET {', '.join(sets)} WHERE id=%s", tuple(args))
            conn.commit()

        # AUDITORÍA: Registrar UPDATE
        registrar_auditoria(
            conn=conn,
            accion='UPDATE',
            tabla='facturas_trns',
            registro_id=fid,
            datos_anteriores=datos_anteriores,
            datos_nuevos=datos_nuevos,
            descripcion=f"Factura {datos_anteriores.get('tipo')} actualizada - PV: {datos_anteriores.get('punto_venta')} / Nro: {datos_anteriores.get('nro_factura')}",
            contexto_override={
                'local': ctx["local"],
                'caja': ctx["caja"],
                'fecha_operacion': str(ctx["fecha"]),
                'turno': ctx["turno"]
            }
        )

        with conn.cursor(dictionary=True) as cur3:
            cur3.execute(
                """
                SELECT id, local, caja, turno, fecha, tipo, punto_venta, nro_factura, comentario, monto, estado,
                       usuario, created_at, updated_at, update_by
                  FROM facturas_trns WHERE id=%s
                """,
                (fid,)
            )
            row = cur3.fetchone()
        return jsonify(success=True, item=row)
    finally:
        try:
            conn.close()
        except Exception:
            pass


@app.delete("/facturas/<int:fid>")
@login_required
@page_access_required("index")
def facturas_delete(fid: int):
    """
    Borra una factura. Requiere can_edit ok con el contexto original de la fila.
    """
    from modules.tabla_auditoria import registrar_auditoria, obtener_registro_anterior

    conn = get_db_connection()
    try:
        with conn.cursor(dictionary=True) as cur:
            cur.execute(
                "SELECT id, local, caja, turno, fecha FROM facturas_trns WHERE id=%s",
                (fid,)
            )
            base = cur.fetchone()
            if not base:
                return jsonify(success=False, msg="No encontrado"), 404

        # AUDITORÍA: Capturar estado completo antes de borrar
        datos_anteriores = obtener_registro_anterior(conn, 'facturas_trns', fid)

        ctx = {
            "local": base["local"],
            "caja":  base["caja"],
            "fecha": str(base["fecha"]),
            "turno": base["turno"],
            "turno_canedit": _f_norm_turno_for_can_edit(base["turno"]),
        }
        ok, resp = _f_check_can_edit_or_409(conn, ctx)
        if not ok:
            return resp

        with conn.cursor() as cur2:
            cur2.execute("DELETE FROM facturas_trns WHERE id=%s", (fid,))
            deleted = cur2.rowcount
            conn.commit()

        # AUDITORÍA: Registrar DELETE
        if datos_anteriores:
            registrar_auditoria(
                conn=conn,
                accion='DELETE',
                tabla='facturas_trns',
                registro_id=fid,
                datos_anteriores=datos_anteriores,
                descripcion=f"Factura {datos_anteriores.get('tipo')} eliminada - PV: {datos_anteriores.get('punto_venta')} / Nro: {datos_anteriores.get('nro_factura')} / Monto: ${datos_anteriores.get('monto', 0):,.2f}",
                contexto_override={
                    'local': ctx["local"],
                    'caja': ctx["caja"],
                    'fecha_operacion': str(ctx["fecha"]),
                    'turno': ctx["turno"]
                }
            )

        if deleted == 0:
            return jsonify(success=False, msg="No encontrado"), 404
        return jsonify(success=True, deleted=deleted)
    finally:
        try:
            conn.close()
        except Exception:
            pass

# =================== FIN BLOQUE FACTURAS ===================




## _________________________________________________ CIERRE CAJA INDIVIDUAL _______________________________________
# ───────────────────────────────────────────
# /api/cierre/resumen  (caja/fecha únicos)
# ───────────────────────────────────────────
@app.route('/api/cierre/resumen')
@login_required
def cierre_resumen():
    local = get_local_param()
    caja  = request.args.get('caja')
    fecha = request.args.get('fecha')
    turno = request.args.get('turno') or 'UNI'  # <-- TURNO

    if not local or not caja or not fecha or not turno:
        return jsonify(error="Parámetros insuficientes"), 400

    # Control de visibilidad por rol
    # MODIFICADO: Permitir a encargados y auditores ver datos antes del cierre
    # para que puedan verificar remesas USD que crean
    lvl = get_user_level()
    conn = get_db_connection()

    cur  = conn.cursor()

    resumen = {}

    try:
        # ===== DETERMINAR SI USAR SNAP TABLES =====
        # Si el local está cerrado, leer desde snap_* (igual que resumen_local)
        cur.execute("""
            SELECT COALESCE(MIN(estado), 1) AS min_estado
            FROM cierres_locales
            WHERE local=%s AND fecha=%s
        """, (local, _normalize_fecha(fecha)))
        row = cur.fetchone()
        local_cerrado = (row is not None and row[0] is not None and int(row[0]) == 0)

        # Determinar tablas a usar
        if local_cerrado:
            T_VENTAS = "snap_ventas"
            T_REMESAS = "remesas_trns"  # Siempre remesas_trns (auditores editan post-cierre)
            T_TARJETAS = "tarjetas_trns"  # Siempre tarjetas_trns (auditores editan post-cierre)
            T_MP = "snap_mercadopago"
            T_RAPPI = "snap_rappi"
            T_PEDIDOSYA = "snap_pedidosya"
            T_GASTOS = "snap_gastos"
            T_FACTURAS = "facturas_trns"  # Siempre facturas_trns (auditores editan post-cierre)
        else:
            T_VENTAS = "ventas_trns"
            T_REMESAS = "remesas_trns"
            T_TARJETAS = "tarjetas_trns"
            T_MP = "mercadopago_trns"
            T_RAPPI = "rappi_trns"
            T_PEDIDOSYA = "pedidosya_trns"
            T_GASTOS = "gastos_trns"
            T_FACTURAS = "facturas_trns"

        # ===== Ventas base (una fila por caja/fecha/turno) =====
        # venta_total
        cur.execute(f"""
            SELECT COALESCE(SUM(venta_total_sistema),0)
              FROM {T_VENTAS}
             WHERE DATE(fecha)=%s AND local=%s AND caja=%s AND turno=%s
        """, (fecha, local, caja, turno))
        row = cur.fetchone()
        resumen['venta_total'] = float(row[0]) if row and row[0] is not None else 0.0

        # venta_z  (ahora desde facturas_trns con tipo='Z')
        cur.execute(f"""
            SELECT COALESCE(SUM(monto),0)
              FROM {T_FACTURAS}
             WHERE DATE(fecha)=%s AND local=%s AND caja=%s AND turno=%s AND tipo='Z'
        """, (fecha, local, caja, turno))
        row = cur.fetchone()
        resumen['venta_z'] = float(row[0]) if row and row[0] is not None else 0.0

        # facturas_a (informativo)
        cur.execute(f"""
            SELECT COALESCE(SUM(monto),0)
              FROM {T_FACTURAS}
             WHERE DATE(fecha)=%s AND local=%s AND caja=%s AND turno=%s AND tipo='A'
        """, (fecha, local, caja, turno))
        row = cur.fetchone()
        resumen['facturas_a'] = float(row[0]) if row and row[0] is not None else 0.0

        # facturas_b (informativo)
        cur.execute(f"""
            SELECT COALESCE(SUM(monto),0)
              FROM {T_FACTURAS}
             WHERE DATE(fecha)=%s AND local=%s AND caja=%s AND turno=%s AND tipo='B'
        """, (fecha, local, caja, turno))
        row = cur.fetchone()
        resumen['facturas_b'] = float(row[0]) if row and row[0] is not None else 0.0

        # DISCOVERY = venta_total - (Z + A + B)
        # Es la plata en negro (ventas no facturadas)
        total_facturas_zab = resumen['venta_z'] + resumen['facturas_a'] + resumen['facturas_b']
        resumen['discovery'] = float(resumen['venta_total'] - total_facturas_zab)

        # ===== Ingresos / medios de cobro =====
        # efectivo (remesas) - usar total_conversion para remesas USD
        # Excluir remesas creadas por anticipos (origen_anticipo_id NOT NULL)
        cur.execute(f"""
            SELECT COALESCE(SUM(
                CASE
                    WHEN divisa = 'USD' AND total_conversion IS NOT NULL THEN total_conversion
                    ELSE monto
                END
            ),0)
              FROM {T_REMESAS}
             WHERE DATE(fecha)=%s AND local=%s AND caja=%s AND turno=%s
               AND (origen_anticipo_id IS NULL)
        """, (fecha, local, caja, turno))
        row = cur.fetchone()
        resumen['efectivo'] = float(row[0]) if row and row[0] is not None else 0.0

        # tarjeta (ventas con tarjeta SIN TIPS)
        cur.execute(f"""
            SELECT COALESCE(SUM(monto),0)
              FROM {T_TARJETAS}
             WHERE DATE(fecha)=%s AND local=%s AND caja=%s AND turno=%s
        """, (fecha, local, caja, turno))
        row = cur.fetchone()
        resumen['tarjeta'] = float(row[0]) if row and row[0] is not None else 0.0

        # mercadopago normal
        cur.execute(f"""
            SELECT COALESCE(SUM(importe),0)
              FROM {T_MP}
             WHERE DATE(fecha)=%s AND local=%s AND tipo='NORMAL' AND caja=%s AND turno=%s
        """, (fecha, local, caja, turno))
        row = cur.fetchone()
        resumen['mercadopago'] = float(row[0]) if row and row[0] is not None else 0.0

        # cuenta corriente (suma: facturas CC antiguas + nuevo sistema de ctas_ctes)
        cur.execute(f"""
            SELECT COALESCE(SUM(monto),0)
              FROM {T_FACTURAS}
             WHERE DATE(fecha)=%s AND local=%s AND caja=%s AND turno=%s AND tipo='CC'
        """, (fecha, local, caja, turno))
        row = cur.fetchone()
        cc_viejas = float(row[0]) if row and row[0] is not None else 0.0

        cur.execute("""
            SELECT COALESCE(SUM(monto),0)
              FROM cuentas_corrientes_trns
             WHERE DATE(fecha)=%s AND local=%s AND caja=%s AND turno=%s AND estado='ok'
        """, (fecha, local, caja, turno))
        row = cur.fetchone()
        cc_nuevas = float(row[0]) if row and row[0] is not None else 0.0

        resumen['cuenta_cte'] = cc_viejas + cc_nuevas

        # rappi
        cur.execute(f"""
            SELECT COALESCE(SUM(monto),0)
              FROM {T_RAPPI}
             WHERE DATE(fecha)=%s AND local=%s AND caja=%s AND turno=%s
        """, (fecha, local, caja, turno))
        row = cur.fetchone()
        resumen['rappi'] = float(row[0]) if row and row[0] is not None else 0.0


        # GASTOS
        cur.execute(f"""
            SELECT COALESCE(SUM(monto),0)
              FROM {T_GASTOS}
             WHERE DATE(fecha)=%s AND local=%s AND caja=%s AND turno=%s
        """, (fecha, local, caja, turno))
        row = cur.fetchone()
        resumen['gastos'] = float(row[0]) if row and row[0] is not None else 0.0


        # pedidosya
        cur.execute(f"""
            SELECT COALESCE(SUM(monto),0)
              FROM {T_PEDIDOSYA}
             WHERE DATE(fecha)=%s AND local=%s AND caja=%s AND turno=%s
        """, (fecha, local, caja, turno))
        row = cur.fetchone()
        resumen['pedidosya'] = float(row[0]) if row and row[0] is not None else 0.0

        # ===== TIPS =====
        # Tips de tarjetas: ahora desde tarjetas_trns.monto_tip
        cur.execute(f"""
            SELECT COALESCE(SUM(monto_tip),0)
              FROM {T_TARJETAS}
             WHERE DATE(fecha)=%s AND local=%s AND caja=%s AND turno=%s
        """, (fecha, local, caja, turno))
        row = cur.fetchone()
        tips_tarjeta = float(row[0]) if row and row[0] is not None else 0.0

        # Tips de MercadoPago (tipo TIP)
        cur.execute(f"""
            SELECT COALESCE(SUM(importe),0)
              FROM {T_MP}
             WHERE DATE(fecha)=%s AND local=%s AND tipo='TIP' AND caja=%s AND turno=%s
        """, (fecha, local, caja, turno))
        row = cur.fetchone()
        tips_mp = float(row[0]) if row and row[0] is not None else 0.0

        resumen['tips'] = tips_tarjeta + tips_mp

        # ===== ANTICIPOS CONSUMIDOS =====
        # Anticipos consumidos (señas usadas para justificar faltantes)
        # Nuevo sistema: usar importe_consumido (ya convertido a pesos para divisas extranjeras)
        cur.execute("""
            SELECT COALESCE(SUM(aec.importe_consumido),0)
              FROM anticipos_estados_caja aec
             WHERE aec.local=%s AND aec.caja=%s AND DATE(aec.fecha)=%s AND aec.turno=%s
               AND aec.estado = 'consumido'
        """, (local, caja, fecha, turno))
        row = cur.fetchone()
        resumen['anticipos'] = float(row[0]) if row and row[0] is not None else 0.0

        # ===== ANTICIPOS RECIBIDOS EN EFECTIVO =====
        # Anticipos recibidos en efectivo en la fecha_pago (fecha de la caja)
        # Estos se RESTAN del total cobrado porque se convertirán en remesas
        # Incluye conversión a ARS para divisas extranjeras (USD, EUR, etc.)
        # IMPORTANTE: Filtra por la caja específica que recibió el anticipo
        cur.execute("""
            SELECT COALESCE(SUM(
                CASE
                    WHEN ar.divisa = 'USD' AND ar.cotizacion_divisa IS NOT NULL
                    THEN ar.importe * ar.cotizacion_divisa
                    WHEN ar.divisa = 'ARS' OR ar.divisa IS NULL
                    THEN ar.importe
                    ELSE ar.importe
                END
            ), 0)
            FROM anticipos_recibidos ar
            INNER JOIN medios_anticipos ma ON ar.medio_pago_id = ma.id
            WHERE DATE(ar.fecha_pago) = %s
              AND ar.local = %s
              AND ar.caja = %s
              AND (ar.turno = %s OR ar.turno IS NULL)
              AND ma.es_efectivo = 1
              AND ar.estado != 'eliminado_global'
        """, (fecha, local, caja, turno))
        row = cur.fetchone()
        resumen['anticipos_efectivo'] = float(row[0]) if row and row[0] is not None else 0.0

        # ===== Total cobrado (medios de cobro + gastos)
        # Las facturas A, B, Z son informativas y NO suman al cobrado
        # Las facturas CC sí suman porque son cuenta corriente (medio de cobro)
        # Los gastos SÍ suman al total cobrado (justifican la venta)
        # Los anticipos consumidos SÍ suman al total cobrado (justifican faltantes)
        # Los anticipos recibidos en efectivo ya NO restan (la remesa espejo se excluye del efectivo)
        resumen['total_cobrado'] = sum([
            resumen.get('efectivo',0.0),
            resumen.get('tarjeta',0.0),
            resumen.get('mercadopago',0.0),
            resumen.get('rappi',0.0),
            resumen.get('pedidosya',0.0),
            resumen.get('cuenta_cte',0.0),  # Cuenta corriente (facturas CC)
            resumen.get('gastos',0.0),      # Gastos justifican la venta
            resumen.get('anticipos',0.0),   # Anticipos consumidos justifican faltantes
        ])

        # ===== Estado de caja (por turno)
        try:
            cur.execute("""
                SELECT estado
                  FROM cajas_estado
                 WHERE DATE(fecha)=%s AND local=%s AND caja=%s AND turno=%s
                 ORDER BY id DESC
                 LIMIT 1
            """, (fecha, local, caja, turno))
            row = cur.fetchone()
            resumen['estado_caja'] = int(row[0]) if row and row[0] is not None else 1  # 1=abierta por defecto
        except Exception:
            resumen['estado_caja'] = 1

        return jsonify(resumen)

    except Exception as e:
        return jsonify(error=str(e)), 500
    finally:
        cur.close()
        conn.close()


#________________ ====== UTILIDADES DE CAJA ABIERTA/CERRADA ====== ________________________________________________________________________
from datetime import datetime
def ensure_estado_row(conn, local: str, caja: str, fecha: str, turno: str = "UNI"):
    """
    Garantiza que exista una fila (local,caja,fecha,turno). Si no existe, la crea como abierta (estado=1).
    """
    turno = (turno or "UNI").upper()
    cur = conn.cursor()
    cur.execute("""
        SELECT id FROM cajas_estado
        WHERE local=%s AND caja=%s AND fecha_operacion=%s AND turno=%s
    """, (local, caja, fecha, turno))
    row = cur.fetchone()
    if not row:
        cur.execute("""
            INSERT INTO cajas_estado (local, caja, fecha_operacion, turno, estado)
            VALUES (%s, %s, %s, %s, 1)
        """, (local, caja, fecha, turno))
        conn.commit()
    cur.close()

def caja_esta_cerrada(conn, local: str, caja: str, fecha: str, turno: str = "UNI") -> bool:
    """
    True si la caja está cerrada para (local,caja,fecha,turno).
    Si no hay fila -> se considera ABIERTA (False).
    """
    turno = (turno or "UNI").upper()
    cur = conn.cursor()
    cur.execute("""
        SELECT estado FROM cajas_estado
        WHERE local=%s AND caja=%s AND fecha_operacion=%s AND turno=%s
    """, (local, caja, fecha, turno))
    row = cur.fetchone()
    cur.close()
    if not row:
        return False
    return int(row[0]) == 0  # 0 = cerrada

def extract_context_from_request():
    """
    Extrae (local, caja, fecha, turno) de la request/sesión.
    """
    local = get_local_param()
    caja  = request.args.get('caja')
    fecha = request.args.get('fecha')
    turno = request.args.get('turno') or "UNI"

    if request.is_json:
        j = request.get_json(silent=True) or {}
        caja  = j.get('caja', caja)
        fecha = j.get('fecha', fecha)
        turno = j.get('turno', turno)
        local = j.get('local', local)

    if turno:
        turno = turno.upper()
    return local, caja, fecha, (turno or "UNI")

def abort_if_cerrada(conn, local, caja, fecha, turno="UNI"):
    """
    Lanza 409 si la caja está cerrada.
    """
    if not (local and caja and fecha):
        abort(400, description="Faltan parámetros de contexto (local/caja/fecha).")
    if caja_esta_cerrada(conn, local, caja, fecha, turno):
        abort(409, description="Caja cerrada: no se puede modificar.")

# ====== ENDPOINTS ======
@app.get('/estado_caja')
@login_required
def estado_caja():
    local, caja, fecha, turno = extract_context_from_request()
    if not (local and caja and fecha):
        return jsonify({"error": "Faltan parámetros local/caja/fecha"}), 400

    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute("""
        SELECT estado FROM cajas_estado
        WHERE local=%s AND caja=%s AND fecha_operacion=%s AND turno=%s
    """, (local, caja, fecha, turno))
    row = cur.fetchone()
    cur.close(); conn.close()

    estado = 1 if (not row) else int(row[0])  # abierta por defecto
    return jsonify({"estado": estado})

## meto helpers a la func de cierre_caja
def _normalize_fecha(fecha):
    # tu impl. actual (la dejo como está)
    return fecha

def ensure_estado_row(conn, local, caja, fecha, turno):
    """Crea la fila (abierta) si no existe para ese local/caja/fecha/turno."""
    cur = conn.cursor()
    cur.execute("""
        INSERT IGNORE INTO cajas_estado (local, caja, turno, fecha_operacion, estado)
        VALUES (%s, %s, %s, %s, 1)
    """, (local, caja, turno, _normalize_fecha(fecha)))
    conn.commit()
    cur.close()

def is_caja_abierta(conn, local, caja, fecha, turno):
    """True si no hay fila o si estado=1 (abierta)."""
    cur = conn.cursor()
    cur.execute("""
        SELECT estado
        FROM cajas_estado
        WHERE local=%s AND caja=%s AND fecha_operacion=%s AND turno=%s
        LIMIT 1
    """, (local, caja, _normalize_fecha(fecha), turno))
    row = cur.fetchone()
    cur.close()
    if row is None:
        return True
    return int(row[0]) == 1
## ahora si la func
@app.post('/cerrar_caja')
@login_required
def cerrar_caja():
    data = request.get_json() or {}
    local   = data.get('local')  or session.get('local')
    caja    = data.get('caja')
    fecha   = data.get('fecha')
    turno   = data.get('turno')            # ← obligatorio
    observacion = data.get('observacion', '')  # ← observación/descargo opcional
    usuario = session.get('username') or data.get('usuario') or 'sistema'

    if not (local and caja and fecha and turno):
        return jsonify(ok=False, msg="Faltan parámetros local/caja/fecha/turno"), 400

    conn = get_db_connection()
    try:
        # asegurar fila abierta
        ensure_estado_row(conn, local, caja, fecha, turno)

        cur = conn.cursor()
        cur.execute("""
            SELECT id, estado
            FROM cajas_estado
            WHERE local=%s AND caja=%s AND fecha_operacion=%s AND turno=%s
            FOR UPDATE
        """, (local, caja, _normalize_fecha(fecha), turno))
        row = cur.fetchone()
        if not row:
            conn.rollback(); cur.close(); conn.close()
            return jsonify(ok=False, msg="No se encontró estado"), 404

        _id, estado = row
        if int(estado) == 0:
            cur.close(); conn.close()
            return jsonify(ok=True, already_closed=True)

        # Actualizar estado con observación
        cur.execute("""
            UPDATE cajas_estado
            SET estado=0, cerrada_en=NOW(), cerrada_por=%s, observacion=%s
            WHERE id=%s
        """, (usuario, observacion, _id))
        conn.commit()

        # Crear snapshot de la caja cerrada
        try:
            create_snapshot_for_local(conn, local, _normalize_fecha(fecha), turno, made_by=usuario)
            conn.commit()
        except Exception as snap_err:
            print(f"⚠️ Error creando snapshot: {snap_err}")
            # No rollback del cierre, solo advertencia

        cur.close(); conn.close()
        return jsonify(ok=True, closed=True)

    except Exception as e:
        try: conn.rollback()
        except: pass
        try: conn.close()
        except: pass
        # loggear e
        return jsonify(ok=False, msg=str(e)), 500


##__________________________ GASTOS PESTAÑA _____________________________-#
# __________________________________ GASTOS _______________________________________
# CRUD + lote, con soporte de turno y bloqueo por estado de caja

@app.route('/api/tipos_gastos')
@login_required
def api_tipos_gastos():
    """Retorna los tipos de gastos normalizados desde la tabla tipos_gastos"""
    try:
        conn = get_db_connection()
        cur = conn.cursor(dictionary=True)
        cur.execute("""
            SELECT codigo, descripcion
            FROM tipos_gastos
            WHERE activo = 1
            ORDER BY orden, descripcion
        """)
        rows = cur.fetchall()
        cur.close()
        conn.close()

        # Convertir a diccionario {codigo: descripcion}
        tipos = {row['codigo']: row['descripcion'] for row in rows}
        return jsonify(success=True, tipos=tipos)
    except Exception as e:
        print(f"❌ ERROR api_tipos_gastos: {e}")
        return jsonify(success=False, msg=str(e)), 500


@app.route('/gastos_cargadas')
@login_required
def gastos_cargadas():
    local = get_local_param()
    caja  = request.args.get('caja')
    fecha = request.args.get('fecha')
    turno = request.args.get('turno')

    if not (local and caja and fecha and turno):
        # Por compatibilidad con el front, devolvemos flags de estado
        return jsonify(success=True, datos=[], estado_caja=1, estado_local=1)

    try:
        conn = get_db_connection()
        cur  = conn.cursor(dictionary=True)

        # ===== Estados para la UI =====
        try:
            # abierta => 1; cerrada => 0
            estado_caja = 1 if is_caja_abierta(conn, local, caja, _normalize_fecha(fecha), turno) else 0
        except Exception:
            estado_caja = 1

        try:
            # usamos tu is_local_closed; si está cerrado -> 0; abierto -> 1
            estado_local = 0 if is_local_closed(conn, local, _normalize_fecha(fecha)) else 1
        except Exception:
            estado_local = 1

        cur.execute("""
            SELECT id, fecha, local, caja, turno, tipo, monto, observaciones, created_at
            FROM gastos_trns
            WHERE local=%s AND caja=%s AND DATE(fecha)=%s AND turno=%s
            ORDER BY id ASC
        """, (local, caja, _normalize_fecha(fecha), turno))
        rows = cur.fetchall()

        cur.close(); conn.close()
        return jsonify(success=True, datos=rows, estado_caja=estado_caja, estado_local=estado_local)

    except Exception as e:
        print("❌ ERROR gastos_cargadas:", e)
        return jsonify(success=False, msg=str(e)), 500


@app.route('/guardar_gastos_lote', methods=['POST'])
@login_required
def guardar_gastos_lote():
    payload = request.get_json() or {}
    caja   = payload.get('caja')
    fecha  = payload.get('fecha')
    turno  = payload.get('turno')
    items  = payload.get('transacciones', []) or []

    # Para auditores: usar local del payload o del request, sino usar get_local_param()
    local   = payload.get('local') or get_local_param()
    usuario = session.get('username') or 'sistema'

    if not (local and caja and fecha and turno):
        return jsonify(success=False, msg="Faltan local/caja/fecha/turno"), 400
    if not items:
        return jsonify(success=False, msg="No se recibieron gastos"), 400

    try:
        conn = get_db_connection()

        user_level = get_user_level()
        fecha_norm = _normalize_fecha(fecha)

        # Verificar si está auditado primero para dar mensaje más claro
        if is_local_auditado(conn, local, fecha_norm):
            conn.close()
            return jsonify(success=False, msg="❌ El local está AUDITADO para esta fecha. No se pueden realizar más modificaciones."), 403

        if not can_edit(conn, local, caja, turno, fecha_norm, user_level):
            conn.close()
            return jsonify(success=False, msg="No tenés permisos para guardar (caja/local cerrados para tu rol)."), 409

        cur = conn.cursor()
        for g in items:
            tipo = (g.get('tipo') or "").strip()
            obs  = (g.get('observaciones') or "").strip()[:45]  # límite 45 chars (viaja como Comment a Oppen)

            # Detalle obligatorio para "Otros Gastos de Operación"
            if 'OTROS GASTOS' in tipo.upper() and not obs:
                cur.close(); conn.close()
                return jsonify(success=False, msg="Detallá qué se compró: es obligatorio para 'Otros Gastos de Operación'"), 400

            # monto puede venir con separadores locales
            mstr = str(g.get('monto', '0')).replace('.', '').replace(',', '.')
            try:
                monto = float(mstr or 0)
            except Exception:
                monto = 0.0

            cur.execute("""
                INSERT INTO gastos_trns
                    (fecha, local, caja, turno, tipo, monto, observaciones, usuario, created_at, estado)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, NOW(), %s)
            """, (_normalize_fecha(fecha), local, caja, turno, tipo, monto, obs, usuario, "revision"))

        conn.commit()
        cur.close(); conn.close()
        return jsonify(success=True)

    except Exception as e:
        print("❌ ERROR guardar_gastos_lote:", e)
        return jsonify(success=False, msg=str(e)), 500


@app.route('/gastos/<int:gasto_id>', methods=['PUT'])
@login_required
def actualizar_gasto(gasto_id):
    data  = request.get_json() or {}
    tipo  = (data.get('tipo') or "").strip()
    # Observaciones puede NO venir desde el lápiz, en ese caso conservamos la actual
    obs_in = data.get('observaciones')  # puede ser None
    if isinstance(obs_in, str):
        obs_in = obs_in.strip()[:45]  # límite 45 chars (viaja como Comment a Oppen)
    monto = data.get('monto')

    # normalizo monto
    try:
        if isinstance(monto, str):
            monto = float(monto.replace('.', '').replace(',', '.'))
        else:
            monto = float(monto or 0)
    except Exception:
        return jsonify(success=False, msg="Monto inválido"), 400

    try:
        conn = get_db_connection()
        cur  = conn.cursor(dictionary=True)

        # 1. Obtener registro anterior para auditoría
        datos_anteriores = obtener_registro_anterior(conn, 'gastos_trns', gasto_id)

        cur.execute("""
            SELECT id, local, caja, fecha, turno, observaciones
            FROM gastos_trns
            WHERE id=%s
        """, (gasto_id,))
        row = cur.fetchone()
        if not row:
            cur.close(); conn.close()
            return jsonify(success=False, msg="Registro no encontrado"), 404

        user_level = get_user_level()

        # Verificar si está auditado primero para dar mensaje más claro
        if is_local_auditado(conn, row['local'], row['fecha']):
            cur.close(); conn.close()
            return jsonify(success=False, msg="❌ El local está AUDITADO para esta fecha. No se pueden realizar más modificaciones."), 403

        if not can_edit(conn, row['local'], row['caja'], row['turno'], row['fecha'], user_level):
            cur.close(); conn.close()
            return jsonify(success=False, msg="No tenés permisos para actualizar (caja/local cerrados para tu rol)."), 409

        final_obs = (obs_in if obs_in is not None else (row.get('observaciones') or "")).strip()

        cur2 = conn.cursor()
        cur2.execute("""
            UPDATE gastos_trns
               SET tipo=%s, monto=%s, observaciones=%s
             WHERE id=%s
        """, (tipo, monto, final_obs, gasto_id))

        conn.commit()

        # 2. Registrar auditoría
        registrar_auditoria(
            conn=conn,
            accion='UPDATE',
            tabla='gastos_trns',
            registro_id=gasto_id,
            datos_anteriores=datos_anteriores,
            datos_nuevos={'tipo': tipo, 'monto': monto, 'observaciones': final_obs},
            contexto_override={'local': row['local'], 'caja': row['caja'], 'fecha_operacion': row['fecha'], 'turno': row['turno']}
        )

        cur2.close(); cur.close(); conn.close()
        return jsonify(success=True)

    except Exception as e:
        print("❌ ERROR actualizar_gasto:", e)
        return jsonify(success=False, msg=str(e)), 500


@app.route('/gastos/<int:gasto_id>', methods=['DELETE'])
@login_required
def borrar_gasto(gasto_id):
    try:
        conn = get_db_connection()
        cur  = conn.cursor(dictionary=True)

        # 1. Obtener registro anterior para auditoría
        datos_anteriores = obtener_registro_anterior(conn, 'gastos_trns', gasto_id)

        cur.execute("""
            SELECT id, local, caja, fecha, turno
            FROM gastos_trns
            WHERE id=%s
        """, (gasto_id,))
        row = cur.fetchone()
        if not row:
            cur.close(); conn.close()
            return jsonify(success=False, msg="Registro no encontrado"), 404

        user_level = get_user_level()

        # Verificar si está auditado primero para dar mensaje más claro
        if is_local_auditado(conn, row['local'], row['fecha']):
            cur.close(); conn.close()
            return jsonify(success=False, msg="❌ El local está AUDITADO para esta fecha. No se pueden realizar más modificaciones."), 403

        if not can_edit(conn, row['local'], row['caja'], row['turno'], row['fecha'], user_level):
            cur.close(); conn.close()
            return jsonify(success=False, msg="No tenés permisos para borrar (caja/local cerrados para tu rol)."), 409

        cur2 = conn.cursor()
        cur2.execute("DELETE FROM gastos_trns WHERE id=%s", (gasto_id,))
        conn.commit()
        deleted = cur2.rowcount

        # 2. Registrar auditoría
        registrar_auditoria(
            conn=conn,
            accion='DELETE',
            tabla='gastos_trns',
            registro_id=gasto_id,
            datos_anteriores=datos_anteriores,
            contexto_override={'local': row['local'], 'caja': row['caja'], 'fecha_operacion': row['fecha'], 'turno': row['turno']}
        )

        cur2.close(); cur.close(); conn.close()
        return jsonify(success=True, deleted=deleted)

    except Exception as e:
        print("❌ ERROR borrar_gasto:", e)
        return jsonify(success=False, msg=str(e)), 500


# ========================================================================
# CUENTAS CORRIENTES
# ========================================================================

@app.route('/api/clientes_cta_cte')
@login_required
def get_clientes_cta_cte():
    """Obtiene la lista de clientes con cuenta corriente"""
    try:
        conn = get_db_connection()
        cur = conn.cursor(dictionary=True)

        cur.execute("""
            SELECT id, nombre_cliente, codigo_oppen
            FROM clientes_cta_cte
            WHERE activo = 1
            ORDER BY
                CASE WHEN codigo_oppen = 'CNGCC' THEN 0 ELSE 1 END,
                nombre_cliente
        """)
        clientes = cur.fetchall()

        cur.close()
        conn.close()
        return jsonify(success=True, clientes=clientes)

    except Exception as e:
        print("❌ ERROR get_clientes_cta_cte:", e)
        return jsonify(success=False, msg=str(e)), 500


@app.route('/ctas_ctes_cargadas')
@login_required
def ctas_ctes_cargadas():
    """Obtiene las cuentas corrientes cargadas para una caja/fecha/turno"""
    local = get_local_param()
    caja = request.args.get('caja')
    fecha = request.args.get('fecha')
    turno = request.args.get('turno')

    if not (local and caja and fecha and turno):
        return jsonify(success=True, datos=[], estado_caja=1, estado_local=1)

    try:
        conn = get_db_connection()
        cur = conn.cursor(dictionary=True)

        # Estados para la UI
        try:
            estado_caja = 1 if is_caja_abierta(conn, local, caja, _normalize_fecha(fecha), turno) else 0
        except Exception:
            estado_caja = 1

        try:
            estado_local = 0 if is_local_closed(conn, local, _normalize_fecha(fecha)) else 1
        except Exception:
            estado_local = 1

        cur.execute("""
            SELECT
                cc.id,
                cc.fecha,
                cc.local,
                cc.caja,
                cc.turno,
                cc.cliente_id,
                cli.nombre_cliente,
                cli.codigo_oppen,
                cc.monto,
                cc.comentario,
                cc.facturada,
                cc.punto_venta,
                cc.nro_comanda,
                cc.sernr_oppen,
                cc.usuario,
                cc.created_at
            FROM cuentas_corrientes_trns cc
            INNER JOIN clientes_cta_cte cli ON cli.id = cc.cliente_id
            WHERE cc.local=%s AND cc.caja=%s AND DATE(cc.fecha)=%s AND cc.turno=%s
              AND cc.estado = 'ok'
            ORDER BY cc.id ASC
        """, (local, caja, _normalize_fecha(fecha), turno))
        rows = cur.fetchall()

        cur.close()
        conn.close()
        return jsonify(success=True, datos=rows, estado_caja=estado_caja, estado_local=estado_local)

    except Exception as e:
        print("❌ ERROR ctas_ctes_cargadas:", e)
        return jsonify(success=False, msg=str(e)), 500


@app.route('/guardar_ctas_ctes_lote', methods=['POST'])
@login_required
def guardar_ctas_ctes_lote():
    """Guarda un lote de cuentas corrientes"""
    payload = request.get_json() or {}
    caja = payload.get('caja')
    local = payload.get('local')
    fecha = payload.get('fecha')
    turno = payload.get('turno')
    items = payload.get('items', [])
    usuario = session.get('username', 'unknown')

    if not (caja and local and fecha and turno):
        return jsonify(success=False, msg="Faltan parámetros obligatorios"), 400

    if not items:
        return jsonify(success=True)  # Nada que guardar

    try:
        conn = get_db_connection()
        cur = conn.cursor(dictionary=True)

        user_level = get_user_level()

        # Verificar si está auditado
        if is_local_auditado(conn, local, fecha):
            cur.close()
            conn.close()
            return jsonify(success=False, msg="❌ El local está AUDITADO para esta fecha. No se pueden realizar más modificaciones."), 403

        # Verificar permisos
        if not can_edit(conn, local, caja, turno, _normalize_fecha(fecha), user_level):
            cur.close()
            conn.close()
            return jsonify(success=False, msg="No tenés permisos para guardar (caja/local cerrados para tu rol)."), 409

        # Insertar cada cuenta corriente
        for item in items:
            cliente_id = item.get('cliente_id')
            monto = item.get('monto')
            comentario = item.get('comentario', '')
            facturada = 1 if item.get('facturada') else 0
            punto_venta = item.get('punto_venta')  # Opcional
            nro_comanda = item.get('nro_comanda')  # Obligatorio

            if not cliente_id or not monto or not nro_comanda:
                cur.close()
                conn.close()
                return jsonify(success=False, msg="Faltan campos obligatorios (cliente, monto o nro_comanda)"), 400

            # Validar: si es CNGCC (Otro cliente), comentario es obligatorio
            cur.execute("SELECT codigo_oppen FROM clientes_cta_cte WHERE id=%s", (cliente_id,))
            cliente_row = cur.fetchone()
            if cliente_row and cliente_row['codigo_oppen'] == 'CNGCC' and not comentario:
                cur.close()
                conn.close()
                return jsonify(success=False, msg="Debe ingresar un comentario para 'Otro cliente'"), 400

            # Validar: nro_comanda NO debe existir ya para este local
            cur.execute("""
                SELECT COUNT(*) as count
                FROM cuentas_corrientes_trns
                WHERE local = %s
                  AND nro_comanda = %s
                  AND estado = 'ok'
            """, (local, nro_comanda))
            duplicado = cur.fetchone()
            if duplicado and duplicado['count'] > 0:
                cur.close()
                conn.close()
                return jsonify(success=False, msg=f"El Nro. Comanda {nro_comanda} ya existe para el local {local}. Por favor, ingresá un número diferente."), 400

            cur.execute("""
                INSERT INTO cuentas_corrientes_trns
                    (fecha, local, caja, turno, cliente_id, monto, comentario, facturada, punto_venta, nro_comanda, usuario, created_at, estado)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW(), 'ok')
            """, (_normalize_fecha(fecha), local, caja, turno, cliente_id, monto, comentario, facturada, punto_venta, nro_comanda, usuario))

        conn.commit()
        cur.close()
        conn.close()
        return jsonify(success=True)

    except Exception as e:
        print("❌ ERROR guardar_ctas_ctes_lote:", e)
        return jsonify(success=False, msg=str(e)), 500


@app.route('/ctas_ctes/<int:cc_id>', methods=['PUT'])
@login_required
def editar_cta_cte(cc_id):
    """Edita una cuenta corriente existente"""
    payload = request.get_json() or {}

    try:
        conn = get_db_connection()
        cur = conn.cursor(dictionary=True)

        # Obtener registro anterior para auditoría
        datos_anteriores = obtener_registro_anterior(conn, 'cuentas_corrientes_trns', cc_id)

        # Obtener datos del registro
        cur.execute("""
            SELECT id, local, caja, fecha, turno, cliente_id, sernr_oppen
            FROM cuentas_corrientes_trns
            WHERE id=%s
        """, (cc_id,))
        row = cur.fetchone()

        if not row:
            cur.close()
            conn.close()
            return jsonify(success=False, msg="Registro no encontrado"), 404

        user_level = get_user_level()

        # Verificar si está auditado
        if is_local_auditado(conn, row['local'], row['fecha']):
            cur.close()
            conn.close()
            return jsonify(success=False, msg="❌ El local está AUDITADO para esta fecha. No se pueden realizar más modificaciones."), 403

        # Verificar permisos
        if not can_edit(conn, row['local'], row['caja'], row['turno'], row['fecha'], user_level):
            cur.close()
            conn.close()
            return jsonify(success=False, msg="No tenés permisos para editar (caja/local cerrados para tu rol)."), 409

        # Cambio de cliente (opcional)
        nuevo_cliente_id = payload.get('cliente_id')
        try:
            nuevo_cliente_id = int(nuevo_cliente_id) if nuevo_cliente_id else None
        except (TypeError, ValueError):
            nuevo_cliente_id = None
        cliente_id_final = row['cliente_id']
        if nuevo_cliente_id and nuevo_cliente_id != row['cliente_id']:
            if row.get('sernr_oppen'):
                cur.close()
                conn.close()
                return jsonify(success=False, msg="Esta cuenta corriente ya fue enviada a Oppen; no se puede cambiar el cliente."), 400
            cur.execute("SELECT id FROM clientes_cta_cte WHERE id=%s AND activo=1", (nuevo_cliente_id,))
            if not cur.fetchone():
                cur.close()
                conn.close()
                return jsonify(success=False, msg="Cliente inválido o inactivo"), 400
            cliente_id_final = nuevo_cliente_id

        # Validar: si es CNGCC, comentario es obligatorio
        comentario = payload.get('comentario', '')
        cur.execute("SELECT codigo_oppen FROM clientes_cta_cte WHERE id=%s", (cliente_id_final,))
        cliente_row = cur.fetchone()
        if cliente_row and cliente_row['codigo_oppen'] == 'CNGCC' and not comentario:
            cur.close()
            conn.close()
            return jsonify(success=False, msg="Debe ingresar un comentario para 'Otro cliente'"), 400

        # Actualizar registro
        monto = payload.get('monto')
        facturada = 1 if payload.get('facturada') else 0
        punto_venta = payload.get('punto_venta')  # Opcional
        nro_comanda = payload.get('nro_comanda')  # Obligatorio

        if not nro_comanda:
            cur.close()
            conn.close()
            return jsonify(success=False, msg="El Nro. Comanda es obligatorio"), 400

        # Validar: nro_comanda NO debe existir ya para este local (excepto en este mismo registro)
        cur.execute("""
            SELECT COUNT(*) as count
            FROM cuentas_corrientes_trns
            WHERE local = %s
              AND nro_comanda = %s
              AND estado = 'ok'
              AND id != %s
        """, (row['local'], nro_comanda, cc_id))
        duplicado = cur.fetchone()
        if duplicado and duplicado['count'] > 0:
            cur.close()
            conn.close()
            return jsonify(success=False, msg=f"El Nro. Comanda {nro_comanda} ya existe para el local {row['local']}. Por favor, ingresá un número diferente."), 400

        cur.execute("""
            UPDATE cuentas_corrientes_trns
            SET monto=%s, comentario=%s, facturada=%s, punto_venta=%s, nro_comanda=%s, cliente_id=%s
            WHERE id=%s
        """, (monto, comentario, facturada, punto_venta, nro_comanda, cliente_id_final, cc_id))

        conn.commit()

        # Registrar en auditoría
        datos_nuevos = obtener_registro_anterior(conn, 'cuentas_corrientes_trns', cc_id)
        registrar_auditoria(
            conn=conn,
            accion='UPDATE',
            tabla='cuentas_corrientes_trns',
            registro_id=cc_id,
            datos_anteriores=datos_anteriores,
            datos_nuevos=datos_nuevos
        )

        cur.close()
        conn.close()
        return jsonify(success=True)

    except Exception as e:
        print("❌ ERROR editar_cta_cte:", e)
        return jsonify(success=False, msg=str(e)), 500


@app.route('/ctas_ctes/<int:cc_id>', methods=['DELETE'])
@login_required
def borrar_cta_cte(cc_id):
    """Elimina una cuenta corriente"""
    try:
        conn = get_db_connection()
        cur = conn.cursor(dictionary=True)

        # Obtener registro anterior para auditoría
        datos_anteriores = obtener_registro_anterior(conn, 'cuentas_corrientes_trns', cc_id)

        cur.execute("""
            SELECT id, local, caja, fecha, turno
            FROM cuentas_corrientes_trns
            WHERE id=%s
        """, (cc_id,))
        row = cur.fetchone()

        if not row:
            cur.close()
            conn.close()
            return jsonify(success=False, msg="Registro no encontrado"), 404

        user_level = get_user_level()

        # Verificar si está auditado
        if is_local_auditado(conn, row['local'], row['fecha']):
            cur.close()
            conn.close()
            return jsonify(success=False, msg="❌ El local está AUDITADO para esta fecha. No se pueden realizar más modificaciones."), 403

        # Verificar permisos
        if not can_edit(conn, row['local'], row['caja'], row['turno'], row['fecha'], user_level):
            cur.close()
            conn.close()
            return jsonify(success=False, msg="No tenés permisos para borrar (caja/local cerrados para tu rol)."), 409

        # Marcar como eliminado
        cur.execute("""
            UPDATE cuentas_corrientes_trns
            SET estado='eliminado'
            WHERE id=%s
        """, (cc_id,))

        deleted = cur.rowcount
        conn.commit()

        # Registrar en auditoría
        registrar_auditoria(
            conn=conn,
            accion='DELETE',
            tabla='cuentas_corrientes_trns',
            registro_id=cc_id,
            usuario=session.get('username', 'unknown'),
            datos_anteriores=datos_anteriores,
            datos_nuevos=None
        )

        cur.close()
        conn.close()
        return jsonify(success=True, deleted=deleted)

    except Exception as e:
        print("❌ ERROR borrar_cta_cte:", e)
        return jsonify(success=False, msg=str(e)), 500





















# ========= API LOCALES =========
@app.route('/api/locales', methods=['GET'])
@login_required
def api_locales():
    """
    Endpoint para obtener la lista de todos los locales.
    Usado por auditores para filtrar en Carga de Datos.
    """
    conn = get_db_connection()
    cur = conn.cursor(dictionary=True)
    try:
        cur.execute("SELECT DISTINCT local FROM locales ORDER BY local")
        locales = cur.fetchall()
        resultado = [l['local'] for l in locales if l['local']]
        print(f"📍 API /api/locales devolviendo: {resultado}")
        return jsonify(locales=resultado)
    except Exception as e:
        print(f"❌ Error en /api/locales: {e}")
        import traceback
        traceback.print_exc()
        return jsonify(error=str(e)), 500
    finally:
        cur.close()
        conn.close()


# ========= API CAJAS POR LOCAL =========
@app.route('/api/cajas', methods=['GET'])
@login_required
def api_cajas():
    """
    Endpoint para obtener las cajas de un local específico.
    Usado por auditores para filtrar en Carga de Datos.
    Query param: local
    """
    local = request.args.get('local')
    if not local:
        return jsonify([])

    conn = get_db_connection()
    cur = conn.cursor(dictionary=True)
    try:
        cur.execute("""
            SELECT DISTINCT caja
            FROM (
                SELECT DISTINCT caja FROM ventas_trns WHERE local = %s
                UNION
                SELECT DISTINCT caja FROM remesas_trns WHERE local = %s
                UNION
                SELECT DISTINCT caja FROM tarjetas_trns WHERE local = %s
            ) AS todas_cajas
            ORDER BY caja
        """, (local, local, local))
        cajas = cur.fetchall()
        return jsonify([c['caja'] for c in cajas if c['caja']])
    except Exception as e:
        return jsonify(error=str(e)), 500
    finally:
        cur.close()
        conn.close()


# ========= API TURNOS POR LOCAL =========
@app.route('/api/turnos', methods=['GET'])
@login_required
def api_turnos():
    """
    Endpoint para obtener los turnos de un local específico.
    Usado por auditores para filtrar en Carga de Datos.
    Query param: local
    """
    local = request.args.get('local')
    if not local:
        return jsonify([])

    conn = get_db_connection()
    cur = conn.cursor()
    try:
        # Usar la MISMA lógica que index() y encargado() (líneas 541-542)
        # Esta query devuelve TODAS las filas donde local coincide
        # Si hay 2 filas para "Alma Cerrito" (una con "Turno día" y otra con "Turno noche"), devuelve ambas
        cur.execute("SELECT turnos FROM locales WHERE local = %s", (local,))
        turnos = [r[0] for r in cur.fetchall() if r[0]] or ['UNI']

        print(f"[/api/turnos] Local='{local}', Turnos={turnos}")
        return jsonify(turnos)
    except Exception as e:
        print(f"❌ Error en /api/turnos: {e}")
        import traceback
        traceback.print_exc()
        return jsonify(['UNI'])
    finally:
        cur.close()
        conn.close()


# ___________ RESUMEN_LOCAL.HTML _____________________________-#
# ========= Vista =========
@app.route("/resumen-local")
@login_required
def resumen_local():
    # NUEVO: Si el usuario tiene múltiples locales y viene parámetro local, actualizar sesión
    local_param = request.args.get('local')
    available_locales = session.get('available_locales', [])

    if local_param and local_param in available_locales:
        # Actualizar local en sesión
        session['local'] = local_param
        # Actualizar society según el nuevo local
        try:
            conn_temp = get_db_connection()
            cur_temp = conn_temp.cursor(dictionary=True)
            cur_temp.execute("SELECT society FROM locales WHERE local = %s LIMIT 1", (local_param,))
            local_info = cur_temp.fetchone()
            if local_info and local_info.get('society'):
                session['society'] = local_info['society']
            cur_temp.close()
            conn_temp.close()
        except:
            pass

    # Variables mínimas para la plantilla
    session.setdefault("username", session.get("username", "USUARIO"))
    session.setdefault("local",    session.get("local",    "Mi Local"))
    session.setdefault("society",  session.get("society",  "Mi Sociedad SA"))
    return render_template("resumen_local.html")


@app.route("/auditoria")
@login_required
@role_min_required(3)  # Solo auditor
def auditoria():
    """
    Página de carga masiva para auditoría.
    Recibe local y fecha como query params desde resumen_local.
    Los filtros están deshabilitados - solo se usan los parámetros de URL.
    """
    import sys
    local = request.args.get('local') or session.get('local')
    fecha = request.args.get('fecha')

    print(f"🔍 /auditoria - Parámetros recibidos: local={local}, fecha={fecha}", file=sys.stderr, flush=True)
    print(f"🔍 /auditoria - Session: {session.get('local')}", file=sys.stderr, flush=True)
    print(f"🔍 /auditoria - Query args: {dict(request.args)}", file=sys.stderr, flush=True)

    # Si no hay parámetros, usar valores de sesión/defaults
    if not local:
        local = session.get('local', '')
    if not fecha:
        from datetime import date
        fecha = date.today().isoformat()

    print(f"🔍 /auditoria - Valores finales: local='{local}', fecha='{fecha}'", file=sys.stderr, flush=True)
    print(f"🔍 /auditoria - Renderizando template", file=sys.stderr, flush=True)

    return render_template("auditor.html", local=local, fecha=fecha)


# ========= Helpers =========
from flask import request, jsonify, session, make_response

def _qsum(cur, sql, params):
    """Suma segura: devuelve float siempre. Funciona con cursores de tupla o dictionary."""
    cur.execute(sql, params)
    row = cur.fetchone()
    if not row:
        return 0.0
    # Si es un diccionario, tomar el primer valor
    if isinstance(row, dict):
        val = next(iter(row.values())) if row else None
    else:
        # Si es una tupla/lista, tomar el primer elemento
        val = row[0] if row else None
    return float(val) if val is not None else 0.0

def _leftpad(num, width):
    try:
        s = str(int(num))
    except Exception:
        s = str(num or "0")
    return s.zfill(width)

def _format_z(pv, nz):
    return f"{_leftpad(pv,5)}-{_leftpad(nz,8)}"

def _fetch_ventas_z(conn, cur, fecha, local):
    """
    Devuelve (items, total):
      items = [{'pv': '5', 'punto_venta': '5', 'numero_z': '1691', 'monto': 1000.0, 'z_display': '00005-00001691'}, ...]
      total = suma de los montos
    (Versión legacy sin nombre de tabla; usa facturas_trns con tipo='Z')
    """
    return _fetch_ventas_z_dyn(cur, fecha, local, "facturas_trns", tipo='Z')

def _sum_cuenta_corriente(conn, cur, fecha, local):
    """Total de Cuenta Corriente, tolerante a diferencias de columnas."""
    try:
        return _qsum(
            cur,
            "SELECT COALESCE(SUM(monto),0) FROM cuenta_corriente_trns WHERE DATE(fecha)=%s AND local=%s",
            (fecha, local),
        )
    except Exception:
        conn.rollback()
        try:
            return _qsum(
                cur,
                "SELECT COALESCE(SUM(importe),0) FROM cuenta_corriente_trns WHERE DATE(fecha)=%s AND local=%s",
                (fecha, local),
            )
        except Exception:
            conn.rollback()
            return 0.0

def _sum_tips_tarjetas_breakdown(cur, table_name, fecha, local):
    """
    Devuelve dict con tips por marca desde tarjetas_trns (usando columna monto_tip).
    Suma por tarjeta (marca normalizada).
    """
    # IMPORTANTE: Solo incluir versión sin acento porque COLLATE utf8mb4_unicode_ci
    # ya hace matching insensible a acentos. Si incluimos ambas variantes se duplican los montos.
    marcas = [
        "VISA", "VISA DEBITO", "VISA PREPAGO",
        "MASTERCARD", "MASTERCARD DEBITO", "MASTERCARD PREPAGO",
        "CABAL", "CABAL DEBITO",
        "AMEX", "MAESTRO",
        "NARANJA", "DECIDIR", "DINERS",
        "PAGOS INMEDIATOS",
        "MAS DELIVERY"
    ]

    # Inicializar breakdown fuera del try para que esté disponible en el except
    breakdown = {}

    try:
        # SUMAR POR MARCA - Usar COLLATE para evitar conflictos de collation
        for marca in marcas:
            cur.execute(
                f"""
                SELECT COALESCE(SUM(monto_tip),0) as total_tip
                FROM {table_name}
                WHERE DATE(fecha)=%s AND local=%s
                  AND UPPER(tarjeta) COLLATE utf8mb4_unicode_ci = %s
                """,
                (fecha, local, marca.upper())
            )
            row = cur.fetchone()
            # Manejar tanto diccionarios como tuplas
            if row:
                if isinstance(row, dict):
                    breakdown[marca] = float(row.get('total_tip') or 0.0)
                else:
                    breakdown[marca] = float(row[0] or 0.0)
            else:
                breakdown[marca] = 0.0

        # SUMA TOTAL DE TODAS LAS MARCAS CONOCIDAS
        total_por_marcas = float(sum(breakdown.values()))

        # SUMA TOTAL DE TODOS LOS TIPS (incluyendo marcas no listadas)
        cur.execute(
            f"""
            SELECT COALESCE(SUM(monto_tip),0) as total_tip
            FROM {table_name}
            WHERE DATE(fecha)=%s AND local=%s
            """,
            (fecha, local)
        )
        row = cur.fetchone()
        # Manejar tanto diccionarios como tuplas
        if row:
            if isinstance(row, dict):
                total_real = float(row.get('total_tip') or 0.0)
            else:
                total_real = float(row[0] or 0.0)
        else:
            total_real = 0.0

        # Si hay diferencia, agregamos una categoría "OTROS" para las marcas no listadas
        if total_real > total_por_marcas:
            otros = total_real - total_por_marcas
            breakdown['OTROS'] = otros
            print(f"⚠️  Tips en marcas no listadas: Local={local}, Fecha={fecha}, Otros={otros}")

        return breakdown, total_real  # Retornar el total REAL (no solo marcas conocidas)
    except Exception as e:
        import traceback
        print(f"❌ Error en _sum_tips_tarjetas_breakdown: {e}")
        print(f"   Tipo de error: {type(e).__name__}")
        traceback.print_exc()
        # Si falla, devolver breakdown vacío y total 0
        return {}, 0.0


def _get_diferencias_detalle(cur, fecha, local, usar_snap=False):
    """
    Calcula las diferencias por caja/turno para mostrar en el acordeón.
    Solo devuelve las cajas/turnos donde diferencia != 0.

    Retorna: lista de dicts [{'caja': 'Caja 1', 'turno': 'MAÑANA', 'diferencia': -100.50, 'descargo': 'Faltó...'}]
    """
    def _extract_first_value(row):
        """Helper para extraer primer valor de dict o tupla"""
        if not row:
            return None
        if isinstance(row, dict):
            return next(iter(row.values())) if row else None
        return row[0]

    f = _normalize_fecha(fecha)
    resultado = []

    # Primero, obtener todas las cajas/turnos del local ese día
    if usar_snap:
        # Si está cerrado, usar snap_*
        cur.execute("""
            SELECT DISTINCT caja, turno
            FROM (
                SELECT caja, turno FROM snap_ventas WHERE local=%s AND DATE(fecha)=%s
                UNION
                SELECT caja, turno FROM snap_remesas WHERE local=%s AND DATE(fecha)=%s
                UNION
                SELECT caja, turno FROM snap_tarjetas WHERE local=%s AND DATE(fecha)=%s
                UNION
                SELECT caja, turno FROM snap_mercadopago WHERE local=%s AND DATE(fecha)=%s
            ) AS todas
            ORDER BY caja, turno
        """, (local, f) * 4)
    else:
        # Si está abierto, usar tablas normales
        cur.execute("""
            SELECT DISTINCT caja, turno
            FROM (
                SELECT caja, turno FROM ventas_trns WHERE local=%s AND DATE(fecha)=%s
                UNION
                SELECT caja, turno FROM remesas_trns WHERE local=%s AND DATE(fecha)=%s
                UNION
                SELECT caja, turno FROM tarjetas_trns WHERE local=%s AND DATE(fecha)=%s
                UNION
                SELECT caja, turno FROM mercadopago_trns WHERE local=%s AND DATE(fecha)=%s
            ) AS todas
            ORDER BY caja, turno
        """, (local, f) * 4)

    def _par(ct):
        return (ct.get('caja'), ct.get('turno')) if isinstance(ct, dict) else (ct[0], ct[1])

    cajas_turnos = [_par(ct) for ct in cur.fetchall()]
    vistos = {(str(c).lower(), str(t).lower()) for c, t in cajas_turnos}
    for sql_extra in (
        "SELECT DISTINCT caja, turno FROM anticipos_estados_caja WHERE local=%s AND DATE(fecha)=%s AND estado='consumido'",
        "SELECT DISTINCT caja, turno FROM cuentas_corrientes_trns WHERE local=%s AND DATE(fecha)=%s AND estado='ok'",
    ):
        cur.execute(sql_extra, (local, f))
        for ct in cur.fetchall():
            c, t = _par(ct)
            if c and t and (str(c).lower(), str(t).lower()) not in vistos:
                vistos.add((str(c).lower(), str(t).lower()))
                cajas_turnos.append((c, t))

    for caja, turno in cajas_turnos:

        # Calcular venta_total para esta caja/turno
        if usar_snap:
            cur.execute("""
                SELECT COALESCE(SUM(venta_total_sistema),0)
                FROM snap_ventas
                WHERE DATE(fecha)=%s AND local=%s AND caja=%s AND turno=%s
            """, (f, local, caja, turno))
        else:
            cur.execute("""
                SELECT COALESCE(SUM(venta_total_sistema),0)
                FROM ventas_trns
                WHERE DATE(fecha)=%s AND local=%s AND caja=%s AND turno=%s
            """, (f, local, caja, turno))

        row = cur.fetchone()
        venta_total = float(_extract_first_value(row) or 0.0) if row else 0.0

        # Calcular total_cobrado (efectivo + tarjeta + mp + rappi + pedidosya + cuenta_cte + gastos)
        total_cobrado = 0.0

        # Efectivo: siempre de remesas_trns y sin las remesas espejo de anticipos, igual que el total global
        cur.execute("""
            SELECT COALESCE(SUM(
                CASE
                    WHEN divisa = 'USD' AND total_conversion IS NOT NULL THEN total_conversion
                    ELSE monto
                END
            ),0) FROM remesas_trns WHERE DATE(fecha)=%s AND local=%s AND caja=%s AND turno=%s
              AND (origen_anticipo_id IS NULL)
        """, (f, local, caja, turno))
        row = cur.fetchone()
        total_cobrado += float(_extract_first_value(row) or 0.0) if row else 0.0

        # Tarjetas
        if usar_snap:
            cur.execute("SELECT COALESCE(SUM(monto),0) FROM snap_tarjetas WHERE DATE(fecha)=%s AND local=%s AND caja=%s AND turno=%s", (f, local, caja, turno))
        else:
            cur.execute("SELECT COALESCE(SUM(monto),0) FROM tarjetas_trns WHERE DATE(fecha)=%s AND local=%s AND caja=%s AND turno=%s", (f, local, caja, turno))
        row = cur.fetchone()
        total_cobrado += float(_extract_first_value(row) or 0.0) if row else 0.0

        # MercadoPago (NORMAL)
        if usar_snap:
            cur.execute("SELECT COALESCE(SUM(importe),0) FROM snap_mercadopago WHERE DATE(fecha)=%s AND local=%s AND tipo='NORMAL' AND caja=%s AND turno=%s", (f, local, caja, turno))
        else:
            cur.execute("SELECT COALESCE(SUM(importe),0) FROM mercadopago_trns WHERE DATE(fecha)=%s AND local=%s AND tipo='NORMAL' AND caja=%s AND turno=%s", (f, local, caja, turno))
        row = cur.fetchone()
        total_cobrado += float(_extract_first_value(row) or 0.0) if row else 0.0

        # Rappi
        if usar_snap:
            cur.execute("SELECT COALESCE(SUM(monto),0) FROM snap_rappi WHERE DATE(fecha)=%s AND local=%s AND caja=%s AND turno=%s", (f, local, caja, turno))
        else:
            cur.execute("SELECT COALESCE(SUM(monto),0) FROM rappi_trns WHERE DATE(fecha)=%s AND local=%s AND caja=%s AND turno=%s", (f, local, caja, turno))
        row = cur.fetchone()
        total_cobrado += float(_extract_first_value(row) or 0.0) if row else 0.0

        # PedidosYa
        if usar_snap:
            cur.execute("SELECT COALESCE(SUM(monto),0) FROM snap_pedidosya WHERE DATE(fecha)=%s AND local=%s AND caja=%s AND turno=%s", (f, local, caja, turno))
        else:
            cur.execute("SELECT COALESCE(SUM(monto),0) FROM pedidosya_trns WHERE DATE(fecha)=%s AND local=%s AND caja=%s AND turno=%s", (f, local, caja, turno))
        row = cur.fetchone()
        total_cobrado += float(_extract_first_value(row) or 0.0) if row else 0.0

        # Cuenta corriente (facturas CC viejas + nuevo sistema)
        if usar_snap:
            cur.execute("SELECT COALESCE(SUM(monto),0) FROM snap_facturas WHERE DATE(fecha)=%s AND local=%s AND caja=%s AND turno=%s AND tipo='CC'", (f, local, caja, turno))
        else:
            cur.execute("SELECT COALESCE(SUM(monto),0) FROM facturas_trns WHERE DATE(fecha)=%s AND local=%s AND caja=%s AND turno=%s AND tipo='CC'", (f, local, caja, turno))
        row = cur.fetchone()
        cc_viejas = float(_extract_first_value(row) or 0.0) if row else 0.0

        cur.execute("SELECT COALESCE(SUM(monto),0) FROM cuentas_corrientes_trns WHERE DATE(fecha)=%s AND local=%s AND caja=%s AND turno=%s AND estado='ok'", (f, local, caja, turno))
        row = cur.fetchone()
        cc_nuevas = float(_extract_first_value(row) or 0.0) if row else 0.0

        total_cobrado += cc_viejas + cc_nuevas

        # Gastos
        if usar_snap:
            cur.execute("SELECT COALESCE(SUM(monto),0) FROM snap_gastos WHERE DATE(fecha)=%s AND local=%s AND caja=%s AND turno=%s", (f, local, caja, turno))
        else:
            cur.execute("SELECT COALESCE(SUM(monto),0) FROM gastos_trns WHERE DATE(fecha)=%s AND local=%s AND caja=%s AND turno=%s", (f, local, caja, turno))
        row = cur.fetchone()
        total_cobrado += float(_extract_first_value(row) or 0.0) if row else 0.0

        # Anticipos Consumidos - SIEMPRE consultar de tablas normales
        # Usar importe_consumido (ya calculado con USD * cotización), igual que el cálculo global
        cur.execute("""
            SELECT COALESCE(SUM(aec.importe_consumido),0)
            FROM anticipos_estados_caja aec
            WHERE aec.local=%s AND aec.caja=%s AND DATE(aec.fecha)=%s AND aec.turno=%s
              AND aec.estado = 'consumido'
        """, (local, caja, f, turno))
        row = cur.fetchone()
        total_cobrado += float(_extract_first_value(row) or 0.0) if row else 0.0

        # Anticipos recibidos en efectivo ya NO restan del total cobrado
        # La remesa espejo se excluye del efectivo (filtro origen_anticipo_id IS NULL arriba)

        # Calcular diferencia
        diferencia = total_cobrado - venta_total

        # Solo incluir si diferencia != 0
        if abs(diferencia) > 0.01:  # Tolerancia de 1 centavo
            # Buscar descargo desde cajas_estado
            cur.execute("""
                SELECT observacion
                FROM cajas_estado
                WHERE local=%s AND caja=%s AND turno=%s AND DATE(fecha_operacion)=%s
                ORDER BY id DESC
                LIMIT 1
            """, (local, caja, turno, f))
            row_obs = cur.fetchone()
            descargo = (_extract_first_value(row_obs) or '').strip() if row_obs else ''

            resultado.append({
                'caja': caja,
                'turno': turno,
                'diferencia': round(diferencia, 2),
                'descargo': descargo
            })

    return resultado


# ========= API GLOBAL =========
@app.route('/api/resumen_local', methods=['GET'])
@login_required
def api_resumen_local():
    """
    Resumen global por local+fecha (suma todas las cajas/turnos).
    Si el local está CERRADO ese día, lee de SNAPSHOTS (tablas snap_*).

    Parámetro adicional 'source' (solo para nivel 3):
    - 'operacion': Forzar lectura de tablas snap_* (datos de operación/cierre nivel 2)
    - 'admin': Forzar lectura de tablas normales (datos de administración/auditoría)
    Si no se especifica 'source', usa la lógica por defecto (cerrado=snap, abierto=normal)
    """
    local = (request.args.get('local') or session.get('local') or '').strip()
    fecha_s = (request.args.get('fecha') or '').strip()
    source = (request.args.get('source') or '').strip().lower()  # 'operacion' o 'admin'

    # DEBUG: Log para Encargados
    user_level = session.get('role_level', 1)
    available_locales = session.get('available_locales', [])
    print(f"[api_resumen_local] Usuario nivel {user_level}, Local solicitado: '{local}', Locales disponibles: {available_locales}")

    if not local or not fecha_s:
        return jsonify(error="Parámetros insuficientes: fecha y local son requeridos"), 400

    f = _normalize_fecha(fecha_s)
    if not f:
        return jsonify(error="Fecha inválida (formato esperado YYYY-MM-DD)"), 400

    conn = get_db_connection()
    cur  = conn.cursor(dictionary=True)
    try:
        # Verificar si el local está cerrado (siempre necesitamos este dato para el payload)
        cur.execute("""
            SELECT COALESCE(MIN(estado), 1) AS min_estado
            FROM cierres_locales
            WHERE local=%s AND fecha=%s
        """, (local, f))
        row = cur.fetchone()
        local_cerrado = (row is not None and row.get('min_estado') is not None and int(row.get('min_estado')) == 0)

        print(f"[api_resumen_local] Estado del local: {'CERRADO' if local_cerrado else 'ABIERTO'}, row={row}")

        # Determinar si usar tablas snap o normales
        usar_snap = False

        if source:
            # Si se especifica 'source', usar ese valor (para niveles 2 y 3)
            usar_snap = (source == 'operacion')
            print(f"[api_resumen_local] Source especificado: '{source}', usar_snap={usar_snap}")
        else:
            # Lógica por defecto: si el local está cerrado, usar snapshots
            usar_snap = local_cerrado
            print(f"[api_resumen_local] Lógica por defecto: local_cerrado={local_cerrado}, usar_snap={usar_snap}")

        # Tablas según el flag usar_snap
        # IMPORTANTE: Facturas y Remesas siempre se leen de *_trns porque los auditores
        # pueden agregar/editar estos datos incluso después del cierre del local
        if usar_snap:
            T_REMESAS    = "remesas_trns"   # SIEMPRE leer de remesas_trns (auditores editan post-cierre)
            T_TARJETAS   = "snap_tarjetas"
            T_MP         = "snap_mercadopago"
            T_RAPPI      = "snap_rappi"
            T_PEDIDOSYA  = "snap_pedidosya"
            T_GASTOS     = "snap_gastos"
            T_VENTAS     = "snap_ventas"
            T_FACTURAS   = "facturas_trns"  # SIEMPRE leer de facturas_trns (auditores editan post-cierre)
        else:
            T_REMESAS    = "remesas_trns"
            T_TARJETAS   = "tarjetas_trns"
            T_MP         = "mercadopago_trns"
            T_RAPPI      = "rappi_trns"
            T_PEDIDOSYA  = "pedidosya_trns"
            T_GASTOS     = "gastos_trns"
            T_VENTAS     = "ventas_trns"
            T_FACTURAS   = "facturas_trns"  # Contiene Z, A, B, CC

        # ===== RESUMEN: venta total, facturas y discovery =====
        venta_total = _qsum(
            cur,
            f"SELECT COALESCE(SUM(venta_total_sistema),0) FROM {T_VENTAS} WHERE DATE(fecha)=%s AND local=%s",
            (f, local),
        )

        # Breakdown Z por PV + Número (tabla facturas con tipo='Z')
        z_items, vta_z_total = _fetch_ventas_z_dyn(cur, f, local, T_FACTURAS, tipo='Z')

        # Total de todas las facturas (Z + A + B + CC)
        total_facturas = _qsum(
            cur,
            f"""SELECT COALESCE(SUM(monto),0)
                FROM {T_FACTURAS}
                WHERE DATE(fecha)=%s AND local=%s AND tipo IN ('Z','A','B','CC')""",
            (f, local),
        )

        # Las Cuentas Corrientes del sistema nuevo también son fiscales:
        # restan al Discovery igual que una Z
        cc_nuevas_fiscal = _qsum(
            cur,
            """SELECT COALESCE(SUM(monto),0)
               FROM cuentas_corrientes_trns
               WHERE DATE(fecha)=%s AND local=%s AND estado='ok'""",
            (f, local),
        ) or 0.0

        # Discovery = Venta Total - (Z + A + B + CC viejas + CC nuevas)
        # Puede ser negativo si la facturación supera la venta total
        discovery = (venta_total or 0.0) - (total_facturas or 0.0) - cc_nuevas_fiscal

        # ===== EFECTIVO (Remesas) - usar total_conversion para USD =====
        # Excluir remesas creadas por anticipos (origen_anticipo_id NOT NULL)
        efectivo_neto = _qsum(
            cur,
            f"""SELECT COALESCE(SUM(
                CASE
                    WHEN divisa = 'USD' AND total_conversion IS NOT NULL THEN total_conversion
                    ELSE monto
                END
            ),0) FROM {T_REMESAS} WHERE DATE(fecha)=%s AND local=%s
              AND (origen_anticipo_id IS NULL)""",
            (f, local),
        )

        # Detalle de remesas retiradas (excluir remesas de anticipo)
        cur.execute(
            f"""SELECT id, nro_remesa, precinto, monto, divisa, monto_usd, cotizacion_divisa, total_conversion, fecha, retirada
                FROM {T_REMESAS}
                WHERE local=%s AND DATE(fecha)=%s AND retirada = 1
                  AND (origen_anticipo_id IS NULL)
                ORDER BY fecha DESC, id DESC""",
            (local, f)
        )
        remesas_retiradas = cur.fetchall()

        # Detalle de remesas no retiradas (excluir remesas de anticipo)
        cur.execute(
            f"""SELECT id, nro_remesa, precinto, monto, divisa, monto_usd, cotizacion_divisa, total_conversion, fecha, retirada
                FROM {T_REMESAS}
                WHERE local=%s AND DATE(fecha)=%s AND retirada = 0
                  AND (origen_anticipo_id IS NULL)
                ORDER BY fecha DESC, id DESC""",
            (local, f)
        )
        remesas_no_retiradas = cur.fetchall()

        # Calcular totales de remesas retiradas y no retiradas
        retiradas_total = sum(
            float(r['total_conversion'] or 0) if r.get('divisa') == 'USD' and r.get('total_conversion') is not None
            else float(r['monto'] or 0)
            for r in remesas_retiradas
        )
        no_retiradas_total = sum(
            float(r['total_conversion'] or 0) if r.get('divisa') == 'USD' and r.get('total_conversion') is not None
            else float(r['monto'] or 0)
            for r in remesas_no_retiradas
        )

        # ===== TARJETAS (ventas por marca) =====
        # IMPORTANTE: Solo incluir versión sin acento porque COLLATE utf8mb4_unicode_ci
        # ya hace matching insensible a acentos. Si incluimos ambas variantes se duplican los montos.
        marcas = [
            "VISA", "VISA DEBITO", "VISA PREPAGO",
            "MASTERCARD", "MASTERCARD DEBITO", "MASTERCARD PREPAGO",
            "CABAL", "CABAL DEBITO",
            "AMEX", "MAESTRO",
            "NARANJA", "DECIDIR", "DINERS",
            "PAGOS INMEDIATOS",
            "MAS DELIVERY"
        ]
        def _sum_tarjeta_from(table_name, marca):
            return _qsum(
                cur,
                f"""
                SELECT COALESCE(SUM(monto),0)
                FROM {table_name}
                WHERE DATE(fecha)=%s AND local=%s
                  AND UPPER(tarjeta) COLLATE utf8mb4_unicode_ci = %s
                """,
                (f, local, marca.upper()),
            ) or 0.0

        tarjetas_det = {m: _sum_tarjeta_from(T_TARJETAS, m) for m in marcas}
        tarjeta_total = float(sum(tarjetas_det.values()))

        # ===== MP, Rappi, PedidosYa =====
        mp_total = _qsum(
            cur,
            f"SELECT COALESCE(SUM(importe),0) FROM {T_MP} WHERE DATE(fecha)=%s AND local=%s AND UPPER(tipo)='NORMAL'",
            (f, local),
        )
        tips_mp = _qsum(
            cur,
            f"SELECT COALESCE(SUM(importe),0) FROM {T_MP} WHERE DATE(fecha)=%s AND local=%s AND UPPER(tipo)='TIP'",
            (f, local),
        )
        rappi_total = _qsum(
            cur,
            f"SELECT COALESCE(SUM(monto),0) FROM {T_RAPPI} WHERE DATE(fecha)=%s AND local=%s",
            (f, local),
        )
        pedidosya_total = _qsum(
            cur,
            f"SELECT COALESCE(SUM(monto),0) FROM {T_PEDIDOSYA} WHERE DATE(fecha)=%s AND local=%s",
            (f, local),
        )

        # ===== GASTOS (total + detalle por tipo) =====
        gastos_total = _qsum(
            cur,
            f"SELECT COALESCE(SUM(monto),0) FROM {T_GASTOS} WHERE DATE(fecha)=%s AND local=%s",
            (f, local),
        )

        # Detalle de gastos por tipo (con JOIN a tipos_gastos)
        gastos_detalle = {}
        try:
            cur.execute(
                f"""
                SELECT g.tipo, COALESCE(tg.descripcion, g.tipo) as descripcion, SUM(g.monto) as total
                FROM {T_GASTOS} g
                LEFT JOIN tipos_gastos tg ON g.tipo COLLATE utf8mb4_unicode_ci = tg.codigo COLLATE utf8mb4_unicode_ci
                WHERE DATE(g.fecha)=%s AND g.local=%s
                GROUP BY g.tipo, tg.descripcion
                ORDER BY tg.orden, g.tipo
                """,
                (f, local)
            )
            rows = cur.fetchall() or []
            for r in rows:
                # Manejar tanto diccionarios como tuplas
                if isinstance(r, dict):
                    tipo_codigo = r.get('tipo')
                    tipo_desc = r.get('descripcion')
                    monto_tipo = float(r.get('total') or 0)
                else:
                    tipo_codigo = r[0]
                    tipo_desc = r[1]
                    monto_tipo = float(r[2] or 0)
                gastos_detalle[tipo_codigo] = {
                    "descripcion": tipo_desc,
                    "monto": monto_tipo
                }
        except Exception as e:
            print(f"⚠️ Error obteniendo detalle de gastos: {e}")
            gastos_detalle = {}

        # ===== ANTICIPOS CONSUMIDOS (total + detalle) =====
        # IMPORTANTE: Los anticipos SIEMPRE se consultan de tablas normales
        # (no hay snap_anticipos todavía, se agregará en futuras versiones)
        anticipos_total = 0.0
        anticipos_items = []
        # Removido el check de usar_snap - siempre consultar de tablas normales
        if True:  # Anticipos solo existen en tablas normales (no hay snap todavía)
            # Total - Nuevo sistema: usar importe_consumido (ya calculado con USD * cotización)
            anticipos_total = _qsum(
                cur,
                """SELECT COALESCE(SUM(aec.importe_consumido),0)
                   FROM anticipos_estados_caja aec
                   WHERE aec.local=%s AND DATE(aec.fecha)=%s
                     AND aec.estado = 'consumido'""",
                (local, f),
            ) or 0.0

            print(f"🔍 DEBUG Anticipos - Local: {local}, Fecha: {f}, Total: {anticipos_total}, usar_snap: {usar_snap}")

            # Detalle (items individuales) - Nuevo sistema
            try:
                cur.execute("""
                    SELECT ar.id, ar.fecha_pago, ar.medio_pago, ar.observaciones, ar.importe,
                           aec.usuario, ar.cliente, aec.caja, aec.fecha,
                           ar.divisa, ar.cotizacion_divisa, aec.importe_consumido
                    FROM anticipos_recibidos ar
                    JOIN anticipos_estados_caja aec ON aec.anticipo_id = ar.id
                    WHERE aec.local=%s AND DATE(aec.fecha)=%s
                      AND aec.estado = 'consumido'
                    ORDER BY ar.id ASC
                """, (local, f))
                rows = cur.fetchall() or []
                print(f"🔍 DEBUG Anticipos - Rows encontrados: {len(rows)}")
                for r in rows:
                    # Manejar tanto diccionarios como tuplas
                    if isinstance(r, dict):
                        divisa = r.get('divisa') or 'ARS'
                        importe_original = float(r.get('importe') or 0)
                        cotizacion = float(r.get('cotizacion_divisa') or 0) if r.get('cotizacion_divisa') else None
                        importe_pesos = float(r.get('importe_consumido') or 0)
                        cliente = r.get('cliente') or ''
                        observaciones = r.get('observaciones') or ''
                        anticipo_id = r.get('id')
                        fecha_pago = r.get('fecha_pago')
                        medio_pago = r.get('medio_pago') or ''
                        usuario = r.get('usuario') or ''
                        caja = r.get('caja') or ''
                    else:
                        divisa = r[9] or 'ARS'
                        importe_original = float(r[4] or 0)
                        cotizacion = float(r[10] or 0) if r[10] else None
                        importe_pesos = float(r[11] or 0)
                        cliente = r[6] or ''
                        observaciones = r[3] or ''
                        anticipo_id = r[0]
                        fecha_pago = r[1]
                        medio_pago = r[2] or ''
                        usuario = r[5] or ''
                        caja = r[7] or ''

                    # Preparar comentario con detalle de divisa extranjera si aplica
                    comentario_base = f"{cliente} - {observaciones}" if cliente or observaciones else ""

                    if divisa != 'ARS' and cotizacion:
                        comentario = f"{comentario_base} | {divisa} {importe_original:,.2f} x ${cotizacion:,.2f}"
                    else:
                        comentario = comentario_base

                    print(f"   - Cliente: {cliente}, Divisa: {divisa}, Importe pesos: {importe_pesos}")
                    anticipos_items.append({
                        "id": anticipo_id,
                        "fecha_anticipo_recibido": str(fecha_pago) if fecha_pago else "",
                        "medio_pago": medio_pago,
                        "comentario": comentario,
                        "monto": importe_pesos,  # Siempre en pesos (ya calculado)
                        "created_by": usuario,  # usuario que consumió
                        "caja": caja,  # caja donde se consumió
                        "divisa": divisa,
                        "importe_original": importe_original,
                        "cotizacion_divisa": cotizacion
                    })
            except Exception as e:
                print(f"⚠️ Error obteniendo detalle de anticipos: {e}")
                import traceback
                traceback.print_exc()

        # ===== FACTURAS (A, B, CC) =====
        # Helper para obtener items de facturas
        def _fetch_facturas_items(tipo):
            try:
                cur.execute(
                    f"""
                    SELECT punto_venta, nro_factura, monto, sernr_oppen, id
                    FROM {T_FACTURAS}
                    WHERE DATE(fecha)=%s AND local=%s AND tipo=%s
                    ORDER BY punto_venta, nro_factura
                    """,
                    (f, local, tipo)
                )
                rows = cur.fetchall() or []
                items = []
                for r in rows:
                    if isinstance(r, dict):
                        pv = r.get('punto_venta')
                        nro = r.get('nro_factura')
                        monto = float(r.get('monto') or 0)
                        sernr = r.get('sernr_oppen')
                        rid = r.get('id')
                    else:
                        pv = r[0]
                        nro = r[1]
                        monto = float(r[2] or 0)
                        sernr = r[3] if len(r) > 3 else None
                        rid = r[4] if len(r) > 4 else None
                    item = {
                        "id": rid,
                        "tabla": "facturas",
                        "pv": str(pv) if pv is not None else "0",
                        "punto_venta": str(pv) if pv is not None else "0",
                        "nro_factura": str(nro),
                        "monto": monto,
                        "z_display": _format_z(pv, nro),
                        "sernr_oppen": int(sernr) if sernr else None
                    }
                    items.append(item)
                return items, sum(i['monto'] for i in items)
            except Exception:
                return [], 0.0

        # Facturas A y B con items
        facturas_a_items, facturas_a = _fetch_facturas_items('A')
        facturas_b_items, facturas_b = _fetch_facturas_items('B')
        facturas_total = float(facturas_a or 0.0) + float(facturas_b or 0.0)

        # Facturas CC (Cuenta Corriente - sistema viejo) - total + items
        facturas_cc = _qsum(
            cur,
            f"SELECT COALESCE(SUM(monto),0) FROM {T_FACTURAS} WHERE DATE(fecha)=%s AND local=%s AND tipo='CC'",
            (f, local),
        )
        facturas_cc_items, _ = _fetch_facturas_items('CC')

        # ===== CTA CTE nuevo sistema (cuentas_corrientes_trns) =====
        cta_cte_nuevas = _qsum(
            cur,
            "SELECT COALESCE(SUM(monto),0) FROM cuentas_corrientes_trns WHERE DATE(fecha)=%s AND local=%s AND estado='ok'",
            (f, local),
        )

        # Items de cuentas corrientes nuevo sistema
        cta_cte_nuevas_items = []
        try:
            cur.execute("""
                SELECT cc.id, cc.monto, cli.nombre_cliente AS cliente, cc.nro_comanda,
                       cc.punto_venta, cc.sernr_oppen
                FROM cuentas_corrientes_trns cc
                LEFT JOIN clientes_cta_cte cli ON cli.id = cc.cliente_id
                WHERE DATE(cc.fecha)=%s AND cc.local=%s AND cc.estado='ok'
                ORDER BY cc.id
            """, (f, local))
            for r in (cur.fetchall() or []):
                if isinstance(r, dict):
                    pv = r.get('punto_venta') or 1
                    nro = r.get('nro_comanda') or r.get('id')
                    cta_cte_nuevas_items.append({
                        "id": r.get('id'),
                        "tabla": "cuentas_corrientes",
                        "pv": str(pv),
                        "punto_venta": str(pv),
                        "nro_factura": str(nro),
                        "monto": float(r.get('monto') or 0),
                        "z_display": _format_z(pv, nro),
                        "cliente": r.get('cliente') or '',
                        "sernr_oppen": int(r['sernr_oppen']) if r.get('sernr_oppen') else None
                    })
                else:
                    pv = r[4] or 1
                    nro = r[3] or r[0]
                    cta_cte_nuevas_items.append({
                        "id": r[0],
                        "tabla": "cuentas_corrientes",
                        "pv": str(pv),
                        "punto_venta": str(pv),
                        "nro_factura": str(nro),
                        "monto": float(r[1] or 0),
                        "z_display": _format_z(pv, nro),
                        "cliente": r[2] or '',
                        "sernr_oppen": int(r[5]) if r[5] else None
                    })
        except Exception as e:
            print(f"⚠️ Error obteniendo items CC nuevas: {e}")
            import traceback
            traceback.print_exc()

        # ===== CTA CTE (legacy - si existe en cuenta_corriente_trns) =====
        cta_cte_legacy = _sum_cuenta_corriente(conn, cur, f, local)

        # Sumamos CC de facturas (viejas) + cta cte nuevo sistema + cta cte legacy
        cta_cte_total = float(facturas_cc or 0.0) + float(cta_cte_nuevas or 0.0) + float(cta_cte_legacy or 0.0)

        # ===== TIPS TARJETAS (detalle por marca + total) =====
        # IMPORTANTE: Si usar_snap=True (Operación), intentamos snap_tarjetas pero puede no tener monto_tip
        # Si usar_snap=False (Administración), usamos tarjetas_trns que SÍ tiene monto_tip
        if usar_snap:
            # Modo Operación: intentar snap_tarjetas, pero si falla (no tiene monto_tip), usar tarjetas_trns
            try:
                tips_tarj_breakdown, tips_tarj_total = _sum_tips_tarjetas_breakdown(cur, T_TARJETAS, f, local)
            except Exception as e:
                print(f"⚠️  snap_tarjetas no tiene monto_tip, usando tarjetas_trns: {e}")
                tips_tarj_breakdown, tips_tarj_total = _sum_tips_tarjetas_breakdown(cur, "tarjetas_trns", f, local)
        else:
            # Modo Administración: usar tarjetas_trns directamente
            tips_tarj_breakdown, tips_tarj_total = _sum_tips_tarjetas_breakdown(cur, T_TARJETAS, f, local)

        tips_total = float(tips_tarj_total or 0.0) + float(tips_mp or 0.0)

        # ===== ANTICIPOS RECIBIDOS EN EFECTIVO =====
        # Anticipos recibidos en efectivo que se RESTAN del total cobrado
        # (porque se convertirán en remesas)
        # SIEMPRE consultar de tablas normales (no hay snap todavía)
        anticipos_efectivo_total = _qsum(
            cur,
            """SELECT COALESCE(SUM(
                CASE
                    WHEN ar.divisa = 'USD' AND ar.cotizacion_divisa IS NOT NULL
                    THEN ar.importe * ar.cotizacion_divisa
                    WHEN ar.divisa = 'ARS' OR ar.divisa IS NULL
                    THEN ar.importe
                    ELSE ar.importe
                END
            ), 0)
            FROM anticipos_recibidos ar
            INNER JOIN medios_anticipos ma ON ar.medio_pago_id = ma.id
            WHERE DATE(ar.fecha_pago) = %s
              AND ar.local = %s
              AND ma.es_efectivo = 1
              AND ar.estado != 'eliminado_global'""",
            (f, local),
        ) or 0.0

        # ===== Totales del panel =====
        # Las facturas A, B, Z NO suman al total cobrado (solo sirven para calcular discovery)
        # Los TIPS tampoco suman al total cobrado
        # Suman: efectivo (sin remesas de anticipo), tarjetas, MP, rappi, pedidosya, CC, gastos, anticipos consumidos
        # Los anticipos en efectivo ya NO restan (la remesa espejo se excluye del efectivo)
        total_cobrado = float(sum([
            efectivo_neto or 0.0,
            tarjeta_total or 0.0,
            mp_total or 0.0,
            rappi_total or 0.0,
            pedidosya_total or 0.0,
            cta_cte_total or 0.0,  # Cuenta corriente (facturas CC)
            gastos_total or 0.0,   # Gastos justifican la venta
            anticipos_total or 0.0,  # Anticipos consumidos
        ]))

        info_total = float(sum([
            efectivo_neto or 0.0,
            tarjeta_total or 0.0,
            mp_total or 0.0,
            rappi_total or 0.0,
            pedidosya_total or 0.0,
            facturas_total or 0.0,
            gastos_total or 0.0,
            cta_cte_total or 0.0,
            tips_total or 0.0,
            anticipos_total or 0.0,
        ]))

        # ===== Diferencias detalladas por caja/turno =====
        diferencias_detalle = _get_diferencias_detalle(cur, fecha_s, local, usar_snap)

        # ===== SerNr Recibo Oppen (si auditado) =====
        sernr_recibo_oppen = None
        try:
            cur.execute("""
                SELECT sernr_recibo_oppen FROM locales_auditados
                WHERE local=%s AND DATE(fecha)=%s AND sernr_recibo_oppen IS NOT NULL
                LIMIT 1
            """, (local, f))
            row_recibo = cur.fetchone()
            if row_recibo:
                sernr_recibo_oppen = int(row_recibo['sernr_recibo_oppen'] if isinstance(row_recibo, dict) else row_recibo[0])
        except Exception:
            pass

        # Agregar timestamp del servidor para validación de datos
        from datetime import datetime
        import pytz
        tz_arg = pytz.timezone('America/Argentina/Buenos_Aires')
        server_timestamp = datetime.now(tz_arg).isoformat()

        payload = {
            "fecha": fecha_s,
            "local": local,
            "local_cerrado": bool(local_cerrado),
            "sernr_recibo_oppen": sernr_recibo_oppen,
            "server_timestamp": server_timestamp,
            "data_source": "snap" if usar_snap else "normal",

            "resumen": {
                "venta_total": float(venta_total or 0.0),
                "total_cobrado": total_cobrado,
                "diferencia": total_cobrado - float(venta_total or 0.0),
                "diferencias_detalle": diferencias_detalle
            },

            "index": {
                "vta_z_total": float(vta_z_total or 0.0),
                "discovery": float(discovery or 0.0),
                "z_items": z_items  # cada item trae pv, numero_z, monto y z_display
            },

            "info": {
                "total": info_total,
                "efectivo": {
                    "total": float(efectivo_neto or 0.0),
                    "remesas": float(efectivo_neto or 0.0),
                    "neto_efectivo": float(efectivo_neto or 0.0),
                    "retiradas": remesas_retiradas,
                    "retiradas_total": float(retiradas_total),
                    "retiradas_count": len(remesas_retiradas),
                    "no_retiradas": remesas_no_retiradas,
                    "no_retiradas_total": float(no_retiradas_total),
                    "no_retiradas_count": len(remesas_no_retiradas)
                },
                "tarjeta": {
                    "total": tarjeta_total,
                    "breakdown": {k: float(v or 0.0) for k, v in tarjetas_det.items()}
                },
                "mercadopago": {
                    "total": float(mp_total or 0.0),
                    "tips": float(tips_mp or 0.0)
                },
                "rappi": { "total": float(rappi_total or 0.0) },
                "pedidosya": { "total": float(pedidosya_total or 0.0) },
                "facturas": {
                    "total": float(facturas_total or 0.0),
                    "a": float(facturas_a or 0.0),
                    "b": float(facturas_b or 0.0),
                    "a_items": facturas_a_items,
                    "b_items": facturas_b_items
                },
                "gastos": {
                    "total": float(gastos_total or 0.0),
                    "detalle": gastos_detalle
                },
                "anticipos": {
                    "total": float(anticipos_total or 0.0),
                    "items": anticipos_items
                },
                "anticipos_efectivo": {
                    "total": float(anticipos_efectivo_total or 0.0)
                },
                "cuenta_cte": {
                    "total": float(cta_cte_total or 0.0),
                    "cc": float(facturas_cc or 0.0),
                    "cc_items": facturas_cc_items,
                    "cc_nuevas_items": cta_cte_nuevas_items,
                    "legacy": float(cta_cte_legacy or 0.0)
                },
                "tips": {
                    "total": float(tips_total or 0.0),
                    "mp": float(tips_mp or 0.0),
                    "tarjetas": float(tips_tarj_total or 0.0),
                    "breakdown": tips_tarj_breakdown  # <<--- DETALLE POR TARJETA
                }
            }
        }

        resp = make_response(jsonify(payload))
        resp.headers['Cache-Control'] = 'no-store, max-age=0'
        return resp

    except Exception as e:
        import traceback
        error_trace = traceback.format_exc()
        print(f"❌ ERROR en /api/resumen_local: {str(e)}")
        print(f"Traceback completo:\n{error_trace}")
        try: conn.rollback()
        except: ...
        return jsonify(error=str(e), traceback=error_trace if app.debug else None), 500
    finally:
        try: cur.close()
        except: ...
        try: conn.close()
        except: ...


def _fetch_ventas_z_dyn(cur, fecha, local, table_name="ventas_z_trns", tipo='Z'):
    """
    Devuelve (items, total) con detección flexible de columnas:
    - Punto de venta: punto_venta | pto_venta | pv | p_venta | punto_de_venta
    - Número Z:      numero_z | nro_z | z_numero | num_z
    - Monto:         monto | importe | total
    items: [{'pv': '5', 'punto_venta': '5', 'numero_z': '1691', 'monto': 1000.0, 'z_display': '00005-00001691'}, ...]
    """
    pv_cols    = ["punto_venta", "pto_venta", "pv", "p_venta", "punto_de_venta"]
    numero_cols = ["nro_factura", "nro_z", "z_numero", "num_z"]
    monto_cols  = ["monto", "importe", "total"]
    last_error = None

    # Intento con PV + Número
    for pvcol in pv_cols:
        for ncol in numero_cols:
            for mcol in monto_cols:
                try:
                    cur.execute(
                        f"""
                        SELECT {pvcol} AS pv, {ncol} AS znum, COALESCE(SUM({mcol}),0) AS total, MIN(id) AS rid
                        FROM {table_name}
                        WHERE DATE(fecha)=%s AND local=%s AND tipo=%s
                        GROUP BY {pvcol}, {ncol}
                        ORDER BY {pvcol}, {ncol}
                        """,
                        (fecha, local, tipo),
                    )
                    rows = cur.fetchall() or []
                    items = []
                    for r in rows:
                        # Manejar tanto diccionarios como tuplas
                        if isinstance(r, dict):
                            pv = r.get('pv')
                            nz = r.get('znum')
                            monto = float(r.get('total') or 0)
                            rid = r.get('rid')
                        else:
                            pv = r[0]
                            nz = r[1]
                            monto = float(r[2] or 0)
                            rid = r[3] if len(r) > 3 else None
                        item = {
                            "id": rid,
                            "pv": str(pv) if pv is not None else "0",
                            "punto_venta": str(pv) if pv is not None else "0",
                            "numero_z": str(nz),
                            "monto": monto,
                        }
                        item["z_display"] = _format_z(item["pv"], item["numero_z"])
                        items.append(item)
                    # Intentar obtener sernr_oppen para cada item
                    try:
                        for item in items:
                            cur.execute(
                                f"SELECT sernr_oppen FROM {table_name} WHERE DATE(fecha)=%s AND local=%s AND tipo=%s AND {pvcol}=%s AND {ncol}=%s AND sernr_oppen IS NOT NULL LIMIT 1",
                                (fecha, local, tipo, item['pv'], item['numero_z'])
                            )
                            sr = cur.fetchone()
                            item['sernr_oppen'] = int(sr['sernr_oppen'] if isinstance(sr, dict) else sr[0]) if sr else None
                    except Exception:
                        for item in items:
                            item['sernr_oppen'] = None
                    return items, sum(i['monto'] for i in items)
                except Exception as e:
                    last_error = e
                    continue

    # Fallback: si no existe PV, agrupo solo por número (PV = '0')
    for ncol in numero_cols:
        for mcol in monto_cols:
            try:
                cur.execute(
                    f"""
                    SELECT {ncol} AS znum, COALESCE(SUM({mcol}),0) AS total
                    FROM {table_name}
                    WHERE DATE(fecha)=%s AND local=%s AND tipo=%s
                    GROUP BY {ncol}
                    ORDER BY {ncol}
                    """,
                    (fecha, local, tipo),
                )
                rows = cur.fetchall() or []
                items = []
                for r in rows:
                    # Manejar tanto diccionarios como tuplas
                    if isinstance(r, dict):
                        nz = r.get('znum')
                        monto = float(r.get('total') or 0)
                    else:
                        nz = r[0]
                        monto = float(r[1] or 0)
                    item = {
                        "pv": "0",
                        "punto_venta": "0",
                        "numero_z": str(nz),
                        "monto": monto,
                    }
                    item["z_display"] = _format_z(item["pv"], item["numero_z"])
                    items.append(item)
                return items, sum(i['monto'] for i in items)
            except Exception as e:
                last_error = e
                continue

    # Si nada funcionó, devolvemos vacío
    return [], 0.0




@app.route('/api/locales_options', methods=['GET'])
@login_required
def api_locales_options():
    lvl = get_user_level()
    conn = get_db_connection()
    try:
        if lvl >= 3:
            cur = conn.cursor()
            cur.execute("SELECT DISTINCT local FROM locales ORDER BY local;")
            locales = [r[0] for r in cur.fetchall()]
            cur.close()
        else:
            locales = [session.get('local')]
        return jsonify(locales=locales)
    finally:
        try: conn.close()
        except: ...




## _______________________________ REPORTERIA REMESAS _______________________


# --- Reportería: Remesas ---
from datetime import date, datetime, timedelta
from io import BytesIO
from flask import send_file, jsonify, render_template, request
from openpyxl import Workbook
from openpyxl.styles import Font, Alignment, Border, Side, PatternFill
from openpyxl.utils import get_column_letter

# Página UI
@app.route("/tesoreria/home")
@login_required
@role_min_required(7)  # Tesoreros (role_level 7+)
def tesoreria_home_new():
    """
    Página de inicio para tesorería con dos opciones principales.
    """
    return render_template("tesoreria_home.html")

@app.route("/reporteria/remesas")
@login_required
@role_min_required(7)  # Tesoreros (role_level 7+) - Carga individual de remesas
def ui_reporteria_remesas():
    """
    Vista de carga individual de remesas para tesoreros.
    Permite cargar el monto real de cada bolsa/remesa.
    NOTA: Esta es la vista HISTÓRICA con filtro de fecha.
    """
    return render_template("reporte_remesas.html")

@app.route("/reporteria/remesas-trabajo")
@login_required
@role_min_required(7)  # Tesoreros (role_level 7+)
def ui_reporteria_remesas_trabajo():
    """
    Vista de TRABAJO para tesoreros.
    Muestra SOLO remesas en estado TRAN (pendientes de contabilizar).
    Sin filtro de fecha - muestra todas las TRAN.
    Read-only - solo visualización.
    """
    return render_template("reporte_remesas_trabajo.html")

@app.route("/reporteria/remesas-tesoreria")
@login_required
@role_min_required(7)  # Tesoreros (role_level 7+) - Resumen por local (solo lectura)
def reporte_remesas_tesoreria_page():
    """
    Vista de resumen agrupado por local para tesorería.
    SOLO LECTURA - Muestra lo cargado previamente en /reporteria/remesas.
    Sirve para reclamar diferencias a los locales.
    """
    return render_template("reporte_remesas_tesoreria.html")


@app.route("/reporteria/ap-efectivo")
@login_required
@role_min_required(3)  # Auditores (nivel 3+)
def reporte_ap_efectivo_page():
    """
    Reporte AP Efectivo (Operaciones) - Versión simplificada para uso diario.
    - "Efectivo" = todas las remesas del día (retiradas + no retiradas)
    - Sin columnas Real y Diferencia
    - AP Proyectada = Saldo Anterior + Efectivo - Saldo a Retirar
    """
    nivel_usuario = get_user_level()
    return render_template("ap_efectivo.html", nivel_usuario=nivel_usuario)


@app.route("/reporteria/ap-efectivo-usd")
@login_required
@role_min_required(3)  # Auditores (nivel 3+)
def reporte_ap_efectivo_usd_page():
    """
    Reporte AP Efectivo USD (Operaciones) - Versión simplificada para uso diario.
    Similar a ap-efectivo pero para remesas en dólares.
    """
    nivel_usuario = get_user_level()
    return render_template("ap_efectivo_usd.html", nivel_usuario=nivel_usuario)


@app.route("/reporteria/resumen-tesoreria")
@login_required
@role_min_required(4)  # Solo Tesoreros (nivel 4+) y admin_tesoreria
def reporte_resumen_tesoreria_page():
    """
    Nuevo reporte visual de tesorería por local con formato similar a Excel de gerencia.
    - Detecta automáticamente si es lunes (muestra fin de semana: Vie, Sáb, Dom)
    - Días normales: solo fecha actual (TRAN vs Real)
    - Incluye sección 'No Enviados' con cálculo de relevancia
    - ACCESO RESTRINGIDO: Solo tesoreros (nivel 4+)
    """
    nivel_usuario = get_user_level()
    return render_template("resumen_tesoreria.html", nivel_usuario=nivel_usuario)


@app.route("/reporteria/resumen-tesoreria-usd")
@login_required
@role_min_required(4)  # Solo Tesoreros (nivel 4+) y admin_tesoreria
def reporte_resumen_tesoreria_usd_page():
    """
    Reporte visual de tesorería USD - Similar a resumen-tesoreria pero:
    - Solo muestra remesas en USD
    - Montos en dólares con 2 decimales
    - Incluye cotización promedio por fecha
    - ACCESO RESTRINGIDO: Solo tesoreros (nivel 4+)
    """
    nivel_usuario = get_user_level()
    return render_template("resumen_tesoreria_usd.html", nivel_usuario=nivel_usuario)


# Helpers DB
def _get_locales(cur):
    """
    Obtiene lista de locales activos.
    Compatible con cursores dictionary y normales.
    """
    # 1) tabla "locales" si existe
    try:
        cur.execute("SELECT DISTINCT local FROM locales ORDER BY local")
        rows = cur.fetchall()
        if rows:
            # Detectar si es dictionary cursor
            if isinstance(rows[0], dict):
                return [r['local'] for r in rows if r['local']]
            else:
                return [r[0] for r in rows if r[0]]
    except Exception:
        pass

    # 2) fallback: distintos locales que tengan actividad
    cur.execute("""
        SELECT DISTINCT local
        FROM (
            SELECT local FROM ventas_trns
            UNION ALL
            SELECT local FROM remesas_trns
        ) t
        ORDER BY 1
    """)
    rows = cur.fetchall()

    # Detectar si es dictionary cursor
    if rows and isinstance(rows[0], dict):
        return [r['local'] for r in rows]
    else:
        return [r[0] for r in rows]

def _sum_remesas_retiradas_misma_fecha(cur, local, fecha):
    """
    Suma de remesas que:
    - Pertenecen a la fecha de caja = fecha
    - Fueron marcadas como retiradas (independientemente de cuándo)
    """
    cur.execute("""
        SELECT COALESCE(SUM(monto),0)
        FROM remesas_trns
        WHERE local=%s
          AND DATE(fecha) = %s
          AND retirada IN (1, 'Si', 'Sí', 'sí', 'si', 'SI', 'SÍ')
    """, (local, fecha))
    r = cur.fetchone()
    return float(r[0] or 0)

def _sum_remesas_otras_fechas_retiradas_hoy(cur, local, fecha_retiro):
    """
    Suma de remesas que:
    - Pertenecen a fechas de caja ANTERIORES a fecha_retiro
    - Fueron marcadas como retiradas en fecha_retiro
    """
    cur.execute("""
        SELECT COALESCE(SUM(monto),0)
        FROM remesas_trns
        WHERE local=%s
          AND DATE(fecha) < %s
          AND DATE(fecha_retirada) = %s
          AND retirada IN (1, 'Si', 'Sí', 'sí', 'si', 'SI', 'SÍ')
    """, (local, fecha_retiro, fecha_retiro))
    r = cur.fetchone()
    return float(r[0] or 0)

def _sum_remesas_no_retiradas(cur, local, hasta_fecha):
    """
    Suma de remesas pendientes de retiro hasta una fecha.
    NOTA: Esta función se mantiene para compatibilidad pero no se usa en el nuevo reporte.
    """
    cur.execute("""
        SELECT COALESCE(SUM(monto),0)
        FROM remesas_trns
        WHERE local=%s
          AND retirada NOT IN (1, 'Si', 'Sí', 'sí', 'si', 'SI', 'SÍ')
          AND (retirada = 0 OR retirada = 'No' OR retirada IS NULL OR retirada = '')
          AND DATE(fecha) <= %s
    """, (local, hasta_fecha))
    r = cur.fetchone()
    return float(r[0] or 0)

def _dia_es_lunes(d):
    return d.weekday() == 0  # 0=Lunes

def _nombre_dia_es(d):
    # Lunes..Domingo capitalizado
    dias = ["Lunes","Martes","Miércoles","Jueves","Viernes","Sábado","Domingo"]
    return dias[d.weekday()]

# Construye el reporte (datos) - NUEVA LÓGICA PARA TESORERÍA
def _build_remesas_report(fecha_sel: date):
    """
    Reporte rediseñado para Tesorería.

    Calcula el TEÓRICO A RECIBIR para una fecha de retiro:
    - Remesas de esa fecha de caja que fueron retiradas
    - Remesas de fechas anteriores que se retiraron en esa fecha

    El objetivo es que tesorería sepa cuánto efectivo debería recibir ese día.
    """
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        dia_label = _nombre_dia_es(fecha_sel)
        locales = _get_locales(cur)
        rows = []

        # Totales
        tot = {
            "remesas_del_dia": 0.0,
            "remesas_anteriores": 0.0,
            "total_teorico": 0.0,
        }

        for loc in locales:
            # 1. Remesas de esta fecha de caja que fueron retiradas
            remesas_del_dia = _sum_remesas_retiradas_misma_fecha(cur, loc, fecha_sel)

            # 2. Remesas de fechas anteriores que se retiraron HOY
            remesas_anteriores = _sum_remesas_otras_fechas_retiradas_hoy(cur, loc, fecha_sel)

            # 3. Total teórico = lo que tesorería debería recibir
            total_teorico = remesas_del_dia + remesas_anteriores

            row = {
                "fecha": fecha_sel.isoformat(),
                "local": loc,
                "remesas_del_dia": remesas_del_dia,
                "remesas_anteriores": remesas_anteriores,
                "total_teorico": total_teorico,
            }

            # Acumular totales
            tot["remesas_del_dia"] += remesas_del_dia
            tot["remesas_anteriores"] += remesas_anteriores
            tot["total_teorico"] += total_teorico

            rows.append(row)

        return {
            "fecha": fecha_sel.isoformat(),
            "dia_label": dia_label,
            "rows": rows,
            "totals": tot,
        }
    finally:
        cur.close()
        conn.close()

# ==================== NUEVO: REPORTE MATRICIAL ====================
def _build_remesas_matrix_report(fecha_desde: date, fecha_hasta: date):
    """
    Reporte MATRICIAL para Tesorería.

    Retorna datos estructurados por LOCAL (filas) x FECHAS (columnas)
    Permite ver de un vistazo múltiples días y hacer click para expandir detalle.

    Estructura de retorno:
    {
        "fechas": ["2025-01-15", "2025-01-16", ...],
        "locales": ["Local 1", "Local 2", ...],
        "matriz": {
            "Local 1": {
                "2025-01-15": {"teorico": 1800, "real": 1700, "dif": -100, "remesas": [...]},
                "2025-01-16": {...}
            },
            ...
        },
        "totales_por_fecha": {
            "2025-01-15": {"teorico": 3100, "real": 3000, "dif": -100},
            ...
        }
    }
    """
    conn = get_db_connection()
    cur = conn.cursor(dictionary=True)
    try:
        locales = _get_locales(cur)

        # Generar lista de fechas en el rango
        fechas = []
        current_date = fecha_desde
        while current_date <= fecha_hasta:
            fechas.append(current_date.isoformat())
            current_date += timedelta(days=1)

        # Estructura para la matriz
        matriz = {}
        totales_por_fecha = {f: {"teorico": 0, "real": 0, "dif": 0} for f in fechas}

        for local in locales:
            matriz[local] = {}

            for fecha_str in fechas:
                fecha_obj = datetime.strptime(fecha_str, "%Y-%m-%d").date()

                # Obtener remesas retiradas en esta fecha para este local
                cur.execute("""
                    SELECT
                        id, nro_remesa, precinto, monto, retirada_por,
                        fecha as fecha_caja, caja, turno, fecha_retirada
                    FROM remesas_trns
                    WHERE local = %s
                      AND DATE(fecha_retirada) = %s
                      AND retirada IN (1, 'Si', 'Sí', 'sí', 'si', 'SI', 'SÍ')
                    ORDER BY id
                """, (local, fecha_obj))

                remesas = cur.fetchall() or []

                # Calcular teórico
                teorico = sum(float(r['monto'] or 0) for r in remesas)

                # Obtener montos reales de cada remesa individual
                reales_por_remesa = {}
                real = 0
                try:
                    # Usar un nuevo cursor para evitar "Unread result found"
                    cur2 = conn.cursor(dictionary=True)
                    cur2.execute("""
                        SELECT remesa_id, monto_real
                        FROM tesoreria_recibido
                        WHERE local = %s AND fecha_retiro = %s AND remesa_id IS NOT NULL
                    """, (local, fecha_obj))

                    for row in cur2.fetchall() or []:
                        reales_por_remesa[row['remesa_id']] = float(row['monto_real']) if row['monto_real'] else 0
                        real += reales_por_remesa[row['remesa_id']]

                    cur2.close()
                except Exception as e:
                    # Tabla no existe o error, usar 0
                    print(f"⚠️ Error consultando tesoreria_recibido: {e}")
                    pass
                dif = teorico - real
                # Determinar estado basado en la diferencia
                if real == 0 and teorico > 0:
                    estado = 'en_transito'
                elif abs(dif) < 0.01:  # Tolerancia de 1 centavo
                    estado = 'recibido'
                elif dif != 0:
                    estado = 'con_diferencia'
                else:
                    estado = None
                observaciones = ''

                # Preparar remesas para el detalle (convertir a formato serializable)
                remesas_detail = []
                for r in remesas:
                    # Convertir fechas a string de forma segura
                    fecha_caja_str = None
                    if r.get('fecha_caja'):
                        if hasattr(r['fecha_caja'], 'isoformat'):
                            fecha_caja_str = r['fecha_caja'].isoformat()
                        else:
                            fecha_caja_str = str(r['fecha_caja'])

                    fecha_retirada_str = None
                    if r.get('fecha_retirada'):
                        if hasattr(r['fecha_retirada'], 'isoformat'):
                            fecha_retirada_str = r['fecha_retirada'].isoformat()
                        else:
                            fecha_retirada_str = str(r['fecha_retirada'])

                    remesas_detail.append({
                        'id': r.get('id'),
                        'nro_remesa': r.get('nro_remesa'),
                        'precinto': r.get('precinto'),
                        'monto': float(r.get('monto') or 0),
                        'real': reales_por_remesa.get(r.get('id'), 0),  # Agregar monto real individual
                        'retirada_por': r.get('retirada_por'),
                        'fecha_caja': fecha_caja_str,
                        'caja': r.get('caja'),
                        'turno': r.get('turno'),
                        'fecha_retirada': fecha_retirada_str
                    })

                matriz[local][fecha_str] = {
                    "teorico": teorico,
                    "real": real,
                    "dif": dif,
                    "estado": estado,
                    "observaciones": observaciones,
                    "remesas": remesas_detail,
                    "tiene_remesas": len(remesas) > 0
                }

                # Acumular totales por fecha
                totales_por_fecha[fecha_str]["teorico"] += teorico
                totales_por_fecha[fecha_str]["real"] += real
                totales_por_fecha[fecha_str]["dif"] += dif

        return {
            "fecha_desde": fecha_desde.isoformat(),
            "fecha_hasta": fecha_hasta.isoformat(),
            "fechas": fechas,
            "locales": locales,
            "matriz": matriz,
            "totales_por_fecha": totales_por_fecha
        }
    finally:
        cur.close()
        conn.close()

# API JSON - Mantener el actual para compatibilidad
@app.route("/api/reportes/remesas")
@login_required
def api_reportes_remesas():
    f = request.args.get("fecha")
    try:
        fecha_sel = datetime.strptime(f, "%Y-%m-%d").date() if f else date.today()
    except Exception:
        return jsonify(error="fecha inválida (YYYY-MM-DD)"), 400

    data = _build_remesas_report(fecha_sel)
    return jsonify(data)

# NUEVO: API para reporte matricial
@app.route("/api/reportes/remesas-matriz")
@login_required
@role_min_required(3)  # Solo auditores y tesorería
def api_reportes_remesas_matriz():
    fecha_desde_str = request.args.get("fecha_desde")
    fecha_hasta_str = request.args.get("fecha_hasta")

    try:
        if fecha_desde_str:
            fecha_desde = datetime.strptime(fecha_desde_str, "%Y-%m-%d").date()
        else:
            # Por defecto: últimos 7 días
            fecha_desde = date.today() - timedelta(days=6)

        if fecha_hasta_str:
            fecha_hasta = datetime.strptime(fecha_hasta_str, "%Y-%m-%d").date()
        else:
            fecha_hasta = date.today()

        # Validar que el rango no sea muy grande (máximo 31 días)
        if (fecha_hasta - fecha_desde).days > 31:
            return jsonify(error="El rango de fechas no puede ser mayor a 31 días"), 400

        data = _build_remesas_matrix_report(fecha_desde, fecha_hasta)
        return jsonify(data)
    except Exception as e:
        import traceback
        error_detail = traceback.format_exc()
        print(f"ERROR en api_reportes_remesas_matriz: {error_detail}")
        return jsonify(error=f"Error al generar reporte: {str(e)}", details=error_detail), 400


@app.route('/api/tesoreria/obtener-real', methods=['GET'])
@login_required
@role_min_required(7)
def api_tesoreria_obtener_real():
    """
    Obtiene el monto real registrado para un local y fecha de retiro.
    Consulta la tabla tesoreria_recibido.
    """
    local = request.args.get('local', '').strip()
    fecha_retiro = request.args.get('fecha_retiro', '').strip()

    if not (local and fecha_retiro):
        return jsonify(success=False, msg='Faltan parámetros'), 400

    try:
        conn = get_db_connection()
        cur = conn.cursor(dictionary=True)

        # Sumar TODAS las remesas individuales de este local y fecha
        cur.execute("""
            SELECT
                SUM(monto_real) as monto_real_total,
                SUM(monto_teorico) as monto_teorico_total,
                COUNT(*) as cantidad_remesas
            FROM tesoreria_recibido
            WHERE local = %s AND fecha_retiro = %s
        """, (local, fecha_retiro))

        resultado = cur.fetchone()
        cur.close()
        conn.close()

        if resultado and resultado['cantidad_remesas'] > 0:
            monto_real = float(resultado['monto_real_total']) if resultado['monto_real_total'] else 0
            monto_teorico = float(resultado['monto_teorico_total']) if resultado['monto_teorico_total'] else 0

            # Determinar estado basado en diferencia
            diferencia = abs(monto_teorico - monto_real)
            if monto_real == 0:
                estado = 'en_transito'
            elif diferencia < 0.01:
                estado = 'recibido'
            else:
                estado = 'con_diferencia'

            return jsonify(
                success=True,
                monto_real=monto_real,
                monto_teorico=monto_teorico,
                estado=estado,
                observaciones='',
                cantidad_remesas=resultado['cantidad_remesas']
            )
        else:
            # No hay registros, devolver 0
            return jsonify(success=True, monto_real=0, monto_teorico=0, estado='en_transito', observaciones='', cantidad_remesas=0)

    except Exception as e:
        print(f"❌ ERROR obtener_real: {e}")
        return jsonify(success=False, msg=str(e)), 500


@app.route('/api/tesoreria/remesas-tran', methods=['GET'])
@login_required
@role_min_required(7)
@rate_limited(max_requests=60, window_seconds=60)
def api_tesoreria_remesas_tran():
    """
    Obtiene TODAS las remesas en estado TRAN (pendientes de contabilizar).
    Sin filtro de fecha - retorna todas las que están en tránsito.

    SEGURIDAD:
    - Rate limiting: 60 requests/min ✅
    """
    try:
        conn = get_db_connection()
        cur = conn.cursor(dictionary=True)

        # Obtener todas las remesas en estado TRAN
        cur.execute("""
            SELECT
                r.id,
                r.fecha,
                r.precinto,
                r.nro_remesa,
                r.local,
                r.caja,
                r.turno,
                r.monto as monto_teorico,
                r.fecha_retirada,
                r.retirada_por,
                r.estado_contable,
                r.fecha_estado_tran,
                COALESCE(t.monto_real, 0) as monto_real
            FROM remesas_trns r
            LEFT JOIN tesoreria_recibido t ON t.remesa_id = r.id
            WHERE r.estado_contable = 'TRAN'
            ORDER BY r.fecha_retirada DESC, r.local, r.caja
        """)

        remesas = cur.fetchall() or []

        # Convertir decimales y fechas a formatos serializables
        for remesa in remesas:
            if remesa.get('monto_teorico'):
                remesa['monto_teorico'] = float(remesa['monto_teorico'])
            if remesa.get('monto_real'):
                remesa['monto_real'] = float(remesa['monto_real'])
            if remesa.get('fecha'):
                remesa['fecha'] = remesa['fecha'].isoformat() if hasattr(remesa['fecha'], 'isoformat') else str(remesa['fecha'])
            if remesa.get('fecha_retirada'):
                remesa['fecha_retirada'] = remesa['fecha_retirada'].isoformat() if hasattr(remesa['fecha_retirada'], 'isoformat') else str(remesa['fecha_retirada'])
            if remesa.get('fecha_estado_tran'):
                remesa['fecha_estado_tran'] = remesa['fecha_estado_tran'].isoformat() if hasattr(remesa['fecha_estado_tran'], 'isoformat') else str(remesa['fecha_estado_tran'])

            # Debug log para remesa 956
            if remesa.get('id') == 956 or remesa.get('nro_remesa') == '438410':
                print(f"🔍 DEBUG Remesa 956/438410: fecha={remesa.get('fecha')}, fecha_retirada={remesa.get('fecha_retirada')}, local={remesa.get('local')}")

        cur.close()
        conn.close()

        return jsonify(success=True, remesas=remesas, count=len(remesas))

    except Exception as e:
        print(f"❌ ERROR remesas-tran: {e}")
        import traceback
        traceback.print_exc()
        return jsonify(success=False, msg=str(e)), 500


@app.route('/api/tesoreria/remesas-detalle', methods=['GET'])
@login_required
@role_min_required(7)
@rate_limited(max_requests=60, window_seconds=60)
def api_tesoreria_remesas_detalle():
    """
    Obtiene TODAS las remesas retiradas en una fecha específica.
    Retorna un array con cada remesa individual (no agrupadas).
    Incluye el monto real y fecha_sello si ya fue registrado en tesoreria_recibido.

    Parámetros:
    - fecha_retiro: fecha en que se marcó como retirada (obligatorio)
    - fecha_sello: fecha de apertura/contabilización (opcional, filtra adicionalmente)

    SEGURIDAD:
    - Rate limiting: 60 requests/min ✅
    """
    fecha_retiro = request.args.get('fecha_retiro', '').strip()
    fecha_sello = request.args.get('fecha_sello', '').strip()

    if not fecha_retiro:
        return jsonify(success=False, msg='Falta fecha_retiro'), 400

    try:
        conn = get_db_connection()
        cur = conn.cursor(dictionary=True)

        # Obtener todas las remesas retiradas en esta fecha
        # IMPORTANTE: fecha_retirada es la fecha en que se marcó como retirada
        cur.execute("""
            SELECT
                id,
                fecha AS fecha_caja,
                precinto,
                nro_remesa,
                local,
                caja,
                turno,
                monto,
                fecha_retirada,
                retirada_por
            FROM remesas_trns
            WHERE retirada IN (1, 'Si', 'Sí', 'sí', 'si', 'SI', 'SÍ')
              AND DATE(fecha_retirada) = %s
            ORDER BY COALESCE(NULLIF(precinto, ''), '9999'), nro_remesa
        """, (fecha_retiro,))

        remesas = cur.fetchall() or []

        # DEBUG: Verificar si precinto y nro_remesa vienen de remesas_trns
        print(f"🔍 DEBUG remesas-detalle: fecha={fecha_retiro}, cantidad={len(remesas)}")
        if remesas:
            print(f"🔍 Primera remesa: precinto={remesas[0].get('precinto')}, nro_remesa={remesas[0].get('nro_remesa')}, local={remesas[0].get('local')}")

        # Para cada remesa, consultar si tiene monto real registrado
        # Usar remesa_id como clave principal (más confiable que precinto/nro_remesa)
        if fecha_sello:
            # Si se proporciona fecha_sello, filtrar por ella
            cur.execute("""
                SELECT remesa_id, monto_real, fecha_sello
                FROM tesoreria_recibido
                WHERE fecha_retiro = %s
                  AND fecha_sello = %s
                  AND remesa_id IS NOT NULL
            """, (fecha_retiro, fecha_sello))
        else:
            # Sin filtro de fecha_sello, traer todas
            cur.execute("""
                SELECT remesa_id, monto_real, fecha_sello
                FROM tesoreria_recibido
                WHERE fecha_retiro = %s AND remesa_id IS NOT NULL
            """, (fecha_retiro,))

        reales = {}
        fechas_sello = {}
        for row in cur.fetchall() or []:
            reales[row['remesa_id']] = float(row['monto_real']) if row['monto_real'] else 0
            fechas_sello[row['remesa_id']] = row['fecha_sello'].isoformat() if row.get('fecha_sello') and hasattr(row['fecha_sello'], 'isoformat') else str(row.get('fecha_sello')) if row.get('fecha_sello') else None

        # Adjuntar el real y fecha_sello a cada remesa individual (si existe)
        for remesa in remesas:
            remesa['real'] = reales.get(remesa['id'], 0)
            remesa['fecha_sello'] = fechas_sello.get(remesa['id'], None)

            # Convertir decimales a float
            if remesa.get('monto'):
                remesa['monto'] = float(remesa['monto'])

        cur.close()
        conn.close()

        print(f"🔍 DEBUG remesas-detalle: Retornando {len(remesas)} remesas")

        return jsonify(success=True, remesas=remesas)

    except Exception as e:
        print(f"❌ ERROR remesas-detalle: {e}")
        import traceback
        traceback.print_exc()
        return jsonify(success=False, msg=str(e)), 500


@app.route('/api/tesoreria/guardar-remesa', methods=['POST'])
@login_required
@role_min_required(7)
@tesoreria_secured(max_requests=30, window_seconds=60)
def api_tesoreria_guardar_remesa():
    """
    Guarda el monto real de UNA remesa específica.
    Actualiza o crea registro en tesoreria_recibido.
    Solo permite guardar si la fecha NO está aprobada.

    SEGURIDAD:
    - CSRF protection ✅
    - Rate limiting: 30 requests/min ✅
    - Audit logging ✅
    """
    data = request.get_json() or {}
    remesa_id = data.get('remesa_id')
    local = data.get('local', '').strip()
    fecha_retiro = data.get('fecha_retiro', '').strip()
    precinto = data.get('precinto', '').strip()
    nro_remesa = data.get('nro_remesa', '').strip()
    monto_real = data.get('monto_real', 0)
    monto_teorico = data.get('monto_teorico', 0)

    if not (local and fecha_retiro and remesa_id):
        return jsonify(success=False, msg='Faltan datos requeridos (local, fecha_retiro, remesa_id)'), 400

    try:
        conn = get_db_connection()
        cur = conn.cursor(dictionary=True)

        username = session.get('username', 'SYSTEM')
        user_id = session.get('user_id')

        # Verificar si la fecha está aprobada
        cur.exeute("""
            SELECT estado FROM tesoreria_aprobaciones
            WHERE fecha_retiro = %s
        """, (fecha_retiro,))
        aprobacion = cur.fetchone()

        if aprobacion and aprobacion['estado'] == 'aprobado':
            cur.close()
            conn.close()
            return jsonify(success=False, msg='No se puede editar. La conciliación de esta fecha ya fue aprobada.'), 403

        # Obtener monto_real anterior para audit log
        cur.execute("""
            SELECT monto_real FROM tesoreria_recibido WHERE remesa_id = %s
        """, (remesa_id,))
        old_record = cur.fetchone()
        old_monto = float(old_record['monto_real']) if old_record else 0

        # Determinar estado según diferencia
        dif = float(monto_teorico) - float(monto_real)
        if monto_real == 0:
            estado = 'en_transito'
        elif abs(dif) < 0.01:  # Tolerancia de 1 centavo
            estado = 'recibido'
        else:
            estado = 'con_diferencia'

        # Obtener fecha de hoy (fecha_sello = fecha de apertura del bolsín)
        from datetime import date
        fecha_sello = date.today().isoformat()

        # Insertar o actualizar remesa individual usando remesa_id
        cur.execute("""
            INSERT INTO tesoreria_recibido
                (remesa_id, local, fecha_retiro, precinto, nro_remesa, monto_teorico, monto_real, estado, fecha_sello, registrado_por, registrado_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW())
            ON DUPLICATE KEY UPDATE
                monto_real = VALUES(monto_real),
                monto_teorico = VALUES(monto_teorico),
                estado = VALUES(estado),
                fecha_sello = VALUES(fecha_sello),
                registrado_por = VALUES(registrado_por),
                registrado_at = NOW()
        """, (remesa_id, local, fecha_retiro, precinto, nro_remesa, monto_teorico, monto_real, estado, fecha_sello, username))

        # NUEVO: Actualizar estado_contable en remesas_trns si se contabilizó
        if float(monto_real) > 0:
            cur.execute("""
                UPDATE remesas_trns
                SET estado_contable = 'Contabilizada',
                    fecha_estado_contabilizada = NOW()
                WHERE id = %s
                  AND estado_contable != 'Contabilizada'
            """, (remesa_id,))

        conn.commit()

        # NUEVO: Registrar en audit log si cambió el monto
        if float(monto_real) != old_monto:
            AuditLogger.log_remesa_change(
                conn, remesa_id, 'monto_real', old_monto, float(monto_real), user_id
            )

        cur.close()
        conn.close()

        return jsonify(success=True, msg='Guardado correctamente', estado=estado)

    except Exception as e:
        print(f"❌ ERROR guardar-remesa: {e}")
        import traceback
        traceback.print_exc()
        try:
            conn.rollback()
        except:
            pass
        return jsonify(success=False, msg=str(e)), 500


@app.route('/api/tesoreria/aprobar-conciliacion', methods=['POST'])
@login_required
@role_min_required(8)
@tesoreria_secured(max_requests=10, window_seconds=60)
def api_aprobar_conciliacion():
    """
    Aprueba la conciliación de una fecha específica.
    Solo admin de tesorería puede aprobar.

    SEGURIDAD:
    - CSRF protection ✅
    - Rate limiting: 10 requests/min ✅
    """
    data = request.get_json() or {}
    fecha_retiro = data.get('fecha_retiro', '').strip()
    observaciones = data.get('observaciones', '').strip()

    if not fecha_retiro:
        return jsonify(success=False, msg='Falta fecha_retiro'), 400

    try:
        conn = get_db_connection()
        cur = conn.cursor(dictionary=True)
        username = session.get('username', 'SYSTEM')

        # Insertar o actualizar aprobación
        cur.execute("""
            INSERT INTO tesoreria_aprobaciones
                (fecha_retiro, estado, aprobado_por, aprobado_at, observaciones)
            VALUES (%s, 'aprobado', %s, NOW(), %s)
            ON DUPLICATE KEY UPDATE
                estado = 'aprobado',
                aprobado_por = VALUES(aprobado_por),
                aprobado_at = NOW(),
                observaciones = VALUES(observaciones)
        """, (fecha_retiro, username, observaciones))

        # Registrar en auditoría
        cur.execute("""
            INSERT INTO tesoreria_aprobaciones_audit
                (fecha_retiro, accion, usuario, observaciones)
            VALUES (%s, 'aprobar', %s, %s)
        """, (fecha_retiro, username, observaciones))

        conn.commit()
        cur.close()
        conn.close()

        return jsonify(success=True, msg='Conciliación aprobada correctamente')

    except Exception as e:
        print(f"❌ ERROR aprobar-conciliacion: {e}")
        import traceback
        traceback.print_exc()
        try:
            conn.rollback()
        except:
            pass
        return jsonify(success=False, msg=str(e)), 500


@app.route('/api/tesoreria/desaprobar-conciliacion', methods=['POST'])
@login_required
@role_min_required(8)
@tesoreria_secured(max_requests=10, window_seconds=60)
def api_desaprobar_conciliacion():
    """
    Desaprueba la conciliación de una fecha específica.

    SEGURIDAD:
    - CSRF protection ✅
    - Rate limiting: 10 requests/min ✅
    """
    data = request.get_json() or {}
    fecha_retiro = data.get('fecha_retiro', '').strip()
    observaciones = data.get('observaciones', '').strip()

    if not fecha_retiro:
        return jsonify(success=False, msg='Falta fecha_retiro'), 400

    if not observaciones:
        return jsonify(success=False, msg='Debes proporcionar un motivo para desaprobar'), 400

    try:
        conn = get_db_connection()
        cur = conn.cursor(dictionary=True)
        username = session.get('username', 'SYSTEM')

        # Actualizar aprobación a desaprobado
        cur.execute("""
            INSERT INTO tesoreria_aprobaciones
                (fecha_retiro, estado, desaprobado_por, desaprobado_at, observaciones)
            VALUES (%s, 'desaprobado', %s, NOW(), %s)
            ON DUPLICATE KEY UPDATE
                estado = 'desaprobado',
                desaprobado_por = VALUES(desaprobado_por),
                desaprobado_at = NOW(),
                observaciones = VALUES(observaciones)
        """, (fecha_retiro, username, observaciones))

        # Registrar en auditoría
        cur.execute("""
            INSERT INTO tesoreria_aprobaciones_audit
                (fecha_retiro, accion, usuario, observaciones)
            VALUES (%s, 'desaprobar', %s, %s)
        """, (fecha_retiro, username, observaciones))

        conn.commit()
        cur.close()
        conn.close()

        return jsonify(success=True, msg='Conciliación desaprobada. Los tesoreros pueden volver a editar.')

    except Exception as e:
        print(f"❌ ERROR desaprobar-conciliacion: {e}")
        import traceback
        traceback.print_exc()
        try:
            conn.rollback()
        except:
            pass
        return jsonify(success=False, msg=str(e)), 500


@app.route('/api/tesoreria/devolver-a-local/<int:remesa_id>', methods=['POST'])
@login_required
@role_min_required(7)
@tesoreria_secured(max_requests=20, window_seconds=60)
def api_devolver_remesa_a_local(remesa_id):
    """
    Devuelve una remesa de estado TRAN a estado Local.
    Se usa cuando la remesa no llegó físicamente a tesorería.
    Registra en auditoría.

    SEGURIDAD:
    - CSRF protection ✅
    - Rate limiting: 20 requests/min ✅
    - Audit logging ✅
    """
    data = request.get_json() or {}
    motivo = data.get('motivo', '').strip()

    if not motivo:
        motivo = 'Remesa no recibida físicamente'

    try:
        conn = get_db_connection()
        cur = conn.cursor(dictionary=True)

        username = session.get('username', 'SYSTEM')
        user_id = session.get('user_id')

        # Obtener datos actuales de la remesa
        cur.execute("""
            SELECT id, local, fecha, caja, turno, estado_contable, fecha_retirada, retirada_por
            FROM remesas_trns
            WHERE id = %s
        """, (remesa_id,))
        remesa = cur.fetchone()

        if not remesa:
            cur.close()
            conn.close()
            return jsonify(success=False, msg='Remesa no encontrada'), 404

        if remesa['estado_contable'] != 'TRAN':
            cur.close()
            conn.close()
            return jsonify(success=False, msg=f'La remesa está en estado {remesa["estado_contable"]}, solo se pueden devolver remesas en TRAN'), 400

        # Guardar datos anteriores para auditoría
        datos_anteriores = {
            'estado_contable': remesa['estado_contable'],
            'retirada': 1,
            'retirada_por': remesa['retirada_por'],
            'fecha_retirada': remesa['fecha_retirada'].strftime('%Y-%m-%d') if remesa['fecha_retirada'] and hasattr(remesa['fecha_retirada'], 'strftime') else str(remesa['fecha_retirada']) if remesa['fecha_retirada'] else None
        }

        # Actualizar remesa: volver a estado Local
        cur.execute("""
            UPDATE remesas_trns
            SET estado_contable = 'Local',
                retirada = 0,
                retirada_por = NULL,
                fecha_retirada = NULL,
                fecha_estado_tran = NULL,
                ult_mod = NOW()
            WHERE id = %s
        """, (remesa_id,))

        # Eliminar registro de tesoreria_recibido si existe
        cur.execute("""
            DELETE FROM tesoreria_recibido
            WHERE remesa_id = %s
        """, (remesa_id,))

        conn.commit()

        # Datos nuevos para auditoría
        datos_nuevos = {
            'estado_contable': 'Local',
            'retirada': 0,
            'retirada_por': None,
            'fecha_retirada': None,
            'motivo_devolucion': motivo
        }

        # Registrar en auditoría
        registrar_auditoria(
            conn=conn,
            accion='UPDATE',
            tabla='remesas_trns',
            registro_id=remesa_id,
            datos_anteriores=datos_anteriores,
            datos_nuevos=datos_nuevos,
            observaciones=f'Remesa devuelta a Local. Motivo: {motivo}'
        )

        cur.close()
        conn.close()

        return jsonify(success=True, msg='Remesa devuelta a estado Local correctamente')

    except Exception as e:
        print(f"❌ ERROR devolver-a-local: {e}")
        import traceback
        traceback.print_exc()
        try:
            conn.rollback()
        except:
            pass
        return jsonify(success=False, msg=str(e)), 500


@app.route('/api/tesoreria/estado-aprobacion', methods=['GET'])
@login_required
@role_min_required(7)  # Tesoreros (level 7+) pueden consultar, solo admin (level 8) puede aprobar
def api_estado_aprobacion():
    """
    Obtiene el estado de aprobación de una fecha.
    Disponible para tesoreros (7+) y admin_tesoreria (8+).
    """
    fecha_retiro = request.args.get('fecha_retiro', '').strip()

    if not fecha_retiro:
        return jsonify(success=False, msg='Falta fecha_retiro'), 400

    try:
        conn = get_db_connection()
        cur = conn.cursor(dictionary=True)

        cur.execute("""
            SELECT estado, aprobado_por, aprobado_at, desaprobado_por, desaprobado_at, observaciones
            FROM tesoreria_aprobaciones
            WHERE fecha_retiro = %s
        """, (fecha_retiro,))

        aprobacion = cur.fetchone()
        cur.close()
        conn.close()

        if aprobacion and aprobacion['estado'] == 'aprobado':
            return jsonify(
                success=True,
                aprobado=True,
                aprobado_por=aprobacion['aprobado_por'],
                fecha_aprobacion=aprobacion['aprobado_at'].isoformat() if aprobacion['aprobado_at'] else None,
                aprobacion=aprobacion  # Mantener compatibilidad con código existente
            )
        else:
            return jsonify(
                success=True,
                aprobado=False,
                aprobacion={'estado': 'pendiente'} if not aprobacion else aprobacion
            )

    except Exception as e:
        print(f"❌ ERROR estado-aprobacion: {e}")
        import traceback
        traceback.print_exc()
        return jsonify(success=False, msg=str(e)), 500


@app.route('/api/tesoreria/audit-log', methods=['GET'])
@login_required
@role_min_required(8)  # Solo admin_tesoreria
@rate_limited(max_requests=30, window_seconds=60)
def api_tesoreria_audit_log():
    """
    Obtiene el log de auditoría de cambios en remesas.
    Solo disponible para admin_tesoreria (level 8+).

    Query params:
    - fecha_desde: YYYY-MM-DD (opcional)
    - fecha_hasta: YYYY-MM-DD (opcional)
    - remesa_id: int (opcional)
    - usuario: string (opcional)
    - limit: int (default: 100, max: 1000)

    SEGURIDAD:
    - Solo admin_tesoreria ✅
    - Rate limiting: 30 requests/min ✅
    """
    fecha_desde = request.args.get('fecha_desde')
    fecha_hasta = request.args.get('fecha_hasta')
    remesa_id = request.args.get('remesa_id')
    usuario = request.args.get('usuario')
    limit = min(int(request.args.get('limit', 100)), 1000)

    try:
        conn = get_db_connection()
        cur = conn.cursor(dictionary=True)

        # Construir query dinámicamente según filtros
        where_clauses = []
        params = []

        if fecha_desde:
            where_clauses.append("DATE(t.changed_at) >= %s")
            params.append(fecha_desde)

        if fecha_hasta:
            where_clauses.append("DATE(t.changed_at) <= %s")
            params.append(fecha_hasta)

        if remesa_id:
            where_clauses.append("t.remesa_id = %s")
            params.append(int(remesa_id))

        if usuario:
            where_clauses.append("t.changed_by_username LIKE %s")
            params.append(f"%{usuario}%")

        where_sql = " AND ".join(where_clauses) if where_clauses else "1=1"

        query = f"""
            SELECT
                t.id,
                t.remesa_id,
                r.local,
                r.precinto,
                r.nro_remesa,
                r.fecha as fecha_remesa,
                t.field_changed,
                t.old_value,
                t.new_value,
                t.changed_by_user_id,
                t.changed_by_username,
                t.ip_address,
                t.changed_at
            FROM tesoreria_audit_log t
            LEFT JOIN remesas_trns r ON r.id = t.remesa_id
            WHERE {where_sql}
            ORDER BY t.changed_at DESC
            LIMIT %s
        """

        params.append(limit)
        cur.execute(query, tuple(params))

        logs = cur.fetchall() or []

        # Convertir datetime a string
        for log in logs:
            if log.get('changed_at'):
                log['changed_at'] = log['changed_at'].isoformat()
            if log.get('fecha_remesa'):
                log['fecha_remesa'] = log['fecha_remesa'].isoformat()

        cur.close()
        conn.close()

        return jsonify(success=True, logs=logs, count=len(logs))

    except Exception as e:
        print(f"❌ ERROR audit-log: {e}")
        import traceback
        traceback.print_exc()
        return jsonify(success=False, msg=str(e)), 500


@app.route('/api/operaciones/ap-efectivo', methods=['GET'])
@login_required
@role_min_required(3)  # Auditores (nivel 3+)
def api_operaciones_ap_efectivo():
    """
    Reporte AP Efectivo (Operaciones) - Versión simplificada para uso operativo diario.

    Diferencias con versión Tesorería:
    - "Efectivo" = TODAS las remesas del día anterior (retiradas + no retiradas)
    - Sin columnas Real y Diferencia
    - AP Proyectada = Saldo Anterior + Efectivo - Saldo a Retirar
    - Saldo a Retirar = 0 para todos EXCEPTO "Ribs Infanta" y "W Infanta"
    """
    from datetime import datetime, timedelta

    try:
        conn = get_db_connection()
        cur = conn.cursor(dictionary=True)

        # Obtener fecha del parámetro o usar fecha actual
        fecha_param = request.args.get('fecha')
        if fecha_param:
            try:
                hoy = datetime.strptime(fecha_param, '%Y-%m-%d').date()
            except:
                hoy = datetime.now().date()
        else:
            hoy = datetime.now().date()

        es_lunes = hoy.weekday() == 0  # 0 = Lunes

        # Determinar fechas a mostrar
        # IMPORTANTE: Las fechas de las COLUMNAS son el día ANTERIOR al filtro
        # Porque el filtro es "el día que abro la caja" y la columna es "el día que se vendió"
        if es_lunes:
            # Fin de semana: Viernes, Sábado, Domingo
            viernes = hoy - timedelta(days=3)
            sabado = hoy - timedelta(days=2)
            domingo = hoy - timedelta(days=1)
            fechas = [viernes, sabado, domingo]
            fecha_labels = [
                viernes.strftime('%d/%m'),
                sabado.strftime('%d/%m'),
                domingo.strftime('%d/%m')
            ]
        else:
            # Solo día anterior (el día que se vendió)
            dia_anterior = hoy - timedelta(days=1)
            fechas = [dia_anterior]
            fecha_labels = [dia_anterior.strftime('%d/%m')]

        # Obtener todos los locales activos (excluyendo Local_Test)
        cur.execute("SELECT DISTINCT local FROM locales ORDER BY local")
        todos_locales = [r['local'] for r in cur.fetchall() if r['local'] and r['local'] != 'Local_Test']

        # Definir segmentos
        segmento2 = ['Nómade', 'Polo House']
        segmento3 = ['Narda Sucre']
        segmento1 = [l for l in todos_locales if l not in segmento2 and l not in segmento3]

        segmentos = [
            {'nombre': 'Principal', 'locales': segmento1},
            {'nombre': 'Segmento 2', 'locales': segmento2},
            {'nombre': 'Narda Sucre', 'locales': segmento3}
        ]

        # Locales especiales que SÍ tienen saldo a retirar calculado
        locales_con_saldo_retirar = ['Ribs Infanta', 'W Infanta']

        # Para cada local, obtener datos por fecha
        datos_por_local = {}
        fecha_ayer = hoy - timedelta(days=1)

        for local in todos_locales:
            datos_por_local[local] = {
                'saldo_anterior': 0,
                'saldo_a_retirar': 0
            }

            for idx, fecha in enumerate(fechas):
                fecha_label = fecha_labels[idx]

                # EFECTIVO = TODAS las remesas del MISMO día de la columna
                # Las columnas ya muestran el día anterior (calculado arriba)
                # Así que consultamos remesas del MISMO día que dice la columna (fecha)
                # Sin filtro de estado_contable ni retirada - TODAS LAS REMESAS sin importar estado
                # Incluye remesas creadas a partir de anticipos en efectivo
                cur.execute("""
                    SELECT SUM(monto) as efectivo_total
                    FROM remesas_trns
                    WHERE local = %s
                      AND DATE(fecha) = %s
                      AND (divisa IS NULL OR divisa = '' OR divisa = 'ARS')
                """, (local, fecha))
                efectivo_data = cur.fetchone()
                efectivo_total = float(efectivo_data['efectivo_total']) if efectivo_data and efectivo_data['efectivo_total'] else 0

                # SOLO PARA W INFANTA Y RIBS INFANTA: Sumar remesas retiradas posteriormente
                # Esto evita duplicar remesas que ya están en el efectivo del día que fueron creadas
                retiradas_posteriores = 0
                if local in locales_con_saldo_retirar:  # W Infanta y Ribs Infanta
                    if es_lunes:
                        # En FDS: Solo sumar remesas retiradas HOY si fueron creadas ANTES del inicio del FDS
                        fecha_inicio_fds = fechas[0]  # Viernes
                        cur.execute("""
                            SELECT SUM(monto) as retiradas_posteriores
                            FROM remesas_trns
                            WHERE local = %s
                              AND fecha_retirada = %s
                              AND DATE(fecha) < %s
                              AND fecha_retirada IS NOT NULL
                              AND (divisa IS NULL OR divisa = '' OR divisa = 'ARS')
                        """, (local, fecha, fecha_inicio_fds))
                    else:
                        # Martes a Viernes: Sumar remesas retiradas HOY si fueron creadas en día diferente
                        cur.execute("""
                            SELECT SUM(monto) as retiradas_posteriores
                            FROM remesas_trns
                            WHERE local = %s
                              AND fecha_retirada = %s
                              AND fecha_retirada != fecha
                              AND fecha_retirada IS NOT NULL
                              AND (divisa IS NULL OR divisa = '' OR divisa = 'ARS')
                        """, (local, fecha))

                    retiradas_data = cur.fetchone()
                    retiradas_posteriores = float(retiradas_data['retiradas_posteriores']) if retiradas_data and retiradas_data['retiradas_posteriores'] else 0

                    # DEBUG temporal
                    if local in ['W Infanta', 'Ribs Infanta'] and retiradas_posteriores > 0:
                        print(f"🔍 DEBUG AP Efectivo: Local={local}, Fecha columna={fecha}, Remesas retiradas posteriormente={retiradas_posteriores}")

                # Sumar efectivo del día + remesas retiradas posteriormente (solo W Infanta y Ribs Infanta)
                efectivo_total_ajustado = efectivo_total + retiradas_posteriores

                # Guardar solo efectivo (sin real ni diferencia)
                datos_por_local[local][fecha_label] = {
                    'efectivo': efectivo_total_ajustado
                }

            # Calcular "Saldo anterior" (igual que antes)
            cur.execute("""
                SELECT SUM(monto) as saldo_historico
                FROM remesas_trns
                WHERE local = %s
                  AND DATE(fecha) < %s
                  AND estado_contable = 'Local'
                  AND retirada = 0
                  AND (divisa IS NULL OR divisa = '' OR divisa = 'ARS')
            """, (local, fecha_ayer))
            saldo_anterior_data = cur.fetchone()
            datos_por_local[local]['saldo_anterior'] = float(saldo_anterior_data['saldo_historico']) if saldo_anterior_data and saldo_anterior_data['saldo_historico'] else 0

            # Calcular "Saldo a retirar"
            # Solo para Ribs Infanta y W Infanta - resto en 0
            if local in locales_con_saldo_retirar:
                cur.execute("""
                    SELECT SUM(monto) as saldo_pendiente
                    FROM remesas_trns
                    WHERE local = %s
                      AND DATE(fecha) = %s
                      AND estado_contable = 'Local'
                      AND retirada = 0
                      AND (divisa IS NULL OR divisa = '' OR divisa = 'ARS')
                """, (local, fecha_ayer))
                saldo_data = cur.fetchone()
                datos_por_local[local]['saldo_a_retirar'] = float(saldo_data['saldo_pendiente']) if saldo_data and saldo_data['saldo_pendiente'] else 0
            else:
                datos_por_local[local]['saldo_a_retirar'] = 0  # Hardcodeado en 0

        # Calcular "No Enviados" (igual que antes)
        cur.execute("""
            SELECT
                local,
                fecha as fecha_caja,
                monto,
                DATEDIFF(CURDATE(), fecha) as dias_transcurridos,
                (monto * (DATEDIFF(CURDATE(), fecha) + 1)) as relevancia
            FROM remesas_trns
            WHERE estado_contable = 'Local'
              AND retirada = 0
              AND (divisa IS NULL OR divisa = '' OR divisa = 'ARS')
            ORDER BY relevancia DESC
            LIMIT 50
        """)
        no_enviados = cur.fetchall()

        # Convertir fechas a string
        for item in no_enviados:
            if item.get('fecha_caja'):
                item['fecha_caja'] = item['fecha_caja'].isoformat()

        cur.close()
        conn.close()

        return jsonify(
            success=True,
            es_lunes=es_lunes,
            fechas=fecha_labels,
            fechas_full=[f.strftime('%Y-%m-%d') for f in fechas],
            segmentos=segmentos,
            datos=datos_por_local,
            no_enviados=no_enviados
        )

    except Exception as e:
        print(f"❌ ERROR ap-efectivo: {e}")
        import traceback
        traceback.print_exc()
        return jsonify(success=False, msg=str(e)), 500


@app.route('/api/operaciones/ap-efectivo-usd', methods=['GET'])
@login_required
@role_min_required(3)  # Auditores (nivel 3+)
def api_operaciones_ap_efectivo_usd():
    """
    Reporte AP Efectivo USD (Operaciones) - Versión simplificada para uso operativo diario.

    Diferencias con versión Tesorería:
    - "Efectivo" = TODAS las remesas USD del día anterior (retiradas + no retiradas)
    - Sin columnas Real y Diferencia
    - AP Proyectada = Saldo Anterior + Efectivo - Saldo a Retirar
    - Saldo a Retirar = 0 para todos EXCEPTO "Ribs Infanta" y "W Infanta"
    """
    from datetime import datetime, timedelta

    try:
        conn = get_db_connection()
        cur = conn.cursor(dictionary=True)

        # Obtener fecha del parámetro o usar fecha actual
        fecha_param = request.args.get('fecha')
        if fecha_param:
            try:
                hoy = datetime.strptime(fecha_param, '%Y-%m-%d').date()
            except:
                hoy = datetime.now().date()
        else:
            hoy = datetime.now().date()

        es_lunes = hoy.weekday() == 0  # 0 = Lunes

        # Determinar fechas a mostrar
        if es_lunes:
            viernes = hoy - timedelta(days=3)
            sabado = hoy - timedelta(days=2)
            domingo = hoy - timedelta(days=1)
            fechas = [viernes, sabado, domingo]
            fecha_labels = [
                viernes.strftime('%d/%m'),
                sabado.strftime('%d/%m'),
                domingo.strftime('%d/%m')
            ]
        else:
            fechas = [hoy]
            fecha_labels = [hoy.strftime('%d/%m')]

        # Obtener todos los locales activos (excluyendo Local_Test)
        cur.execute("SELECT DISTINCT local FROM locales ORDER BY local")
        todos_locales = [r['local'] for r in cur.fetchall() if r['local'] and r['local'] != 'Local_Test']

        # Definir segmentos
        segmento2 = ['Nómade', 'Polo House']
        segmento3 = ['Narda Sucre']
        segmento1 = [l for l in todos_locales if l not in segmento2 and l not in segmento3]

        segmentos = [
            {'nombre': 'Principal', 'locales': segmento1},
            {'nombre': 'Segmento 2', 'locales': segmento2},
            {'nombre': 'Narda Sucre', 'locales': segmento3}
        ]

        # Locales especiales que SÍ tienen saldo a retirar calculado
        locales_con_saldo_retirar = ['Ribs Infanta', 'W Infanta']

        datos_por_local = {}
        fecha_ayer = hoy - timedelta(days=1)

        for local in todos_locales:
            datos_por_local[local] = {
                'saldo_anterior': 0,
                'saldo_a_retirar': 0
            }

            for idx, fecha in enumerate(fechas):
                fecha_label = fecha_labels[idx]

                # Calcular fecha -1 del filtro (día anterior a la fecha del reporte)
                fecha_efectivo = fecha - timedelta(days=1)

                # EFECTIVO = TODAS las remesas USD del día ANTERIOR a la fecha del reporte
                # Sin filtro de estado_contable ni retirada - TODAS LAS REMESAS sin importar estado
                # Incluye remesas creadas a partir de anticipos en efectivo (mismo día)
                cur.execute("""
                    SELECT
                        SUM(monto_usd) as efectivo_total_usd,
                        AVG(cotizacion_divisa) as cotizacion_promedio
                    FROM remesas_trns
                    WHERE local = %s
                      AND DATE(fecha) = %s
                      AND divisa = 'USD'
                """, (local, fecha_efectivo))
                efectivo_data = cur.fetchone()
                efectivo_total_usd = float(efectivo_data['efectivo_total_usd']) if efectivo_data and efectivo_data['efectivo_total_usd'] else 0
                cotizacion_promedio = float(efectivo_data['cotizacion_promedio']) if efectivo_data and efectivo_data['cotizacion_promedio'] else 0

                # SOLO PARA W INFANTA Y RIBS INFANTA: Sumar remesas USD retiradas posteriormente
                # Esto evita duplicar remesas que ya están en el efectivo del día que fueron creadas
                retiradas_posteriores_usd = 0
                if local in locales_con_saldo_retirar:  # W Infanta y Ribs Infanta
                    if es_lunes:
                        # En FDS: Solo sumar remesas retiradas HOY si fueron creadas ANTES del inicio del FDS
                        fecha_inicio_fds = fechas[0] - timedelta(days=1)  # Viernes -1
                        cur.execute("""
                            SELECT SUM(monto_usd) as retiradas_posteriores_usd
                            FROM remesas_trns
                            WHERE local = %s
                              AND fecha_retirada = %s
                              AND DATE(fecha) < %s
                              AND fecha_retirada IS NOT NULL
                              AND divisa = 'USD'
                        """, (local, fecha_efectivo, fecha_inicio_fds))
                    else:
                        # Martes a Viernes: Sumar remesas retiradas HOY si fueron creadas en día diferente
                        cur.execute("""
                            SELECT SUM(monto_usd) as retiradas_posteriores_usd
                            FROM remesas_trns
                            WHERE local = %s
                              AND fecha_retirada = %s
                              AND fecha_retirada != fecha
                              AND fecha_retirada IS NOT NULL
                              AND divisa = 'USD'
                        """, (local, fecha_efectivo))

                    retiradas_data = cur.fetchone()
                    retiradas_posteriores_usd = float(retiradas_data['retiradas_posteriores_usd']) if retiradas_data and retiradas_data['retiradas_posteriores_usd'] else 0

                # Sumar efectivo del día + remesas retiradas posteriormente (solo W Infanta y Ribs Infanta)
                efectivo_total_usd_ajustado = efectivo_total_usd + retiradas_posteriores_usd

                # Guardar solo efectivo (sin real ni diferencia)
                datos_por_local[local][fecha_label] = {
                    'efectivo': efectivo_total_usd_ajustado,
                    'cotizacion': cotizacion_promedio
                }

            # Calcular "Saldo anterior" (igual que antes)
            cur.execute("""
                SELECT SUM(monto_usd) as saldo_historico_usd
                FROM remesas_trns
                WHERE local = %s
                  AND DATE(fecha) < %s
                  AND divisa = 'USD'
                  AND estado_contable = 'Local'
                  AND retirada = 0
            """, (local, fecha_ayer))
            saldo_anterior_data = cur.fetchone()
            datos_por_local[local]['saldo_anterior'] = float(saldo_anterior_data['saldo_historico_usd']) if saldo_anterior_data and saldo_anterior_data['saldo_historico_usd'] else 0

            # Calcular "Saldo a retirar"
            # Solo para Ribs Infanta y W Infanta - resto en 0
            if local in locales_con_saldo_retirar:
                cur.execute("""
                    SELECT SUM(monto_usd) as saldo_pendiente_usd
                    FROM remesas_trns
                    WHERE local = %s
                      AND DATE(fecha) = %s
                      AND divisa = 'USD'
                      AND estado_contable = 'Local'
                      AND retirada = 0
                """, (local, fecha_ayer))
                saldo_data = cur.fetchone()
                datos_por_local[local]['saldo_a_retirar'] = float(saldo_data['saldo_pendiente_usd']) if saldo_data and saldo_data['saldo_pendiente_usd'] else 0
            else:
                datos_por_local[local]['saldo_a_retirar'] = 0  # Hardcodeado en 0

        # No Enviados (remesas USD en estado Local)
        cur.execute("""
            SELECT
                local,
                fecha as fecha_caja,
                monto_usd as monto,
                cotizacion_divisa,
                DATEDIFF(CURDATE(), fecha) as dias_transcurridos,
                (monto_usd * (DATEDIFF(CURDATE(), fecha) + 1)) as relevancia
            FROM remesas_trns
            WHERE divisa = 'USD'
              AND estado_contable = 'Local'
              AND retirada = 0
            ORDER BY relevancia DESC
            LIMIT 50
        """)
        no_enviados = cur.fetchall()

        # Convertir fechas a string
        for item in no_enviados:
            if item.get('fecha_caja'):
                item['fecha_caja'] = item['fecha_caja'].isoformat()

        cur.close()
        conn.close()

        return jsonify(
            success=True,
            es_lunes=es_lunes,
            fechas=fecha_labels,
            fechas_full=[f.strftime('%Y-%m-%d') for f in fechas],
            segmentos=segmentos,
            datos=datos_por_local,
            no_enviados=no_enviados
        )

    except Exception as e:
        print(f"❌ ERROR ap-efectivo-usd: {e}")
        import traceback
        traceback.print_exc()
        return jsonify(success=False, msg=str(e)), 500


@app.route('/api/tesoreria/resumen-por-local', methods=['GET'])
@login_required
@role_min_required(4)  # Solo Tesoreros (nivel 4+) y admin_tesoreria
def api_tesoreria_resumen_por_local():
    """
    Nuevo reporte de tesorería agrupado por local con formato de gerencia.

    Detecta automáticamente:
    - Si es LUNES → Muestra fin de semana (Viernes, Sábado, Domingo)
    - Otros días → Solo fecha actual

    Segmenta locales en 3 grupos:
    1. Principal (todos menos Nómade, Polo House, Narda Sucre)
    2. Nómade + Polo House
    3. Narda Sucre

    También incluye sección "No Enviados" con cálculo de relevancia.
    """
    from datetime import datetime, timedelta

    try:
        conn = get_db_connection()
        cur = conn.cursor(dictionary=True)

        # Obtener fecha del parámetro o usar fecha actual
        fecha_param = request.args.get('fecha')
        if fecha_param:
            try:
                hoy = datetime.strptime(fecha_param, '%Y-%m-%d').date()
            except:
                hoy = datetime.now().date()
        else:
            hoy = datetime.now().date()

        es_lunes = hoy.weekday() == 0  # 0 = Lunes

        # Determinar fechas a mostrar
        # IMPORTANTE: Las fechas de las COLUMNAS son el día ANTERIOR al filtro
        # Porque el filtro es "el día que abro la caja" y la columna es "el día que se vendió"
        if es_lunes:
            # Fin de semana: Viernes, Sábado, Domingo
            viernes = hoy - timedelta(days=3)
            sabado = hoy - timedelta(days=2)
            domingo = hoy - timedelta(days=1)
            fechas = [viernes, sabado, domingo]
            fecha_labels = [
                viernes.strftime('%d/%m'),
                sabado.strftime('%d/%m'),
                domingo.strftime('%d/%m')
            ]
        else:
            # Solo día anterior (el día que se vendió)
            dia_anterior = hoy - timedelta(days=1)
            fechas = [dia_anterior]
            fecha_labels = [dia_anterior.strftime('%d/%m')]

        # Obtener todos los locales activos
        cur.execute("SELECT DISTINCT local FROM locales ORDER BY local")
        todos_locales = [r['local'] for r in cur.fetchall() if r['local']]

        # Definir segmentos
        segmento2 = ['Nómade', 'Polo House']
        segmento3 = ['Narda Sucre']
        segmento1 = [l for l in todos_locales if l not in segmento2 and l not in segmento3]

        segmentos = [
            {'nombre': 'Principal', 'locales': segmento1},
            {'nombre': 'Segmento 2', 'locales': segmento2},
            {'nombre': 'Narda Sucre', 'locales': segmento3}
        ]

        # Para cada local, obtener datos por fecha
        datos_por_local = {}

        for local in todos_locales:
            datos_por_local[local] = {
                'saldo_anterior': 0,    # Remesas anteriores al día previo (acumulado histórico)
                'saldo_a_retirar': 0    # Remesas del día anterior que no fueron retiradas
            }

            for idx, fecha in enumerate(fechas):
                fecha_label = fecha_labels[idx]

                # Obtener monto teórico de todas las remesas retiradas en esta fecha
                # SIN filtro de estado - necesitamos el teórico aunque ya esté contabilizada
                # Incluye remesas que ya fueron contabilizadas (estado_contable = 'Contabilizada')
                cur.execute("""
                    SELECT
                        SUM(r.monto) as tran_total,
                        COUNT(*) as cantidad_tran
                    FROM remesas_trns r
                    WHERE r.local = %s
                      AND DATE(r.fecha_retirada) = %s
                      AND (r.retirada = 1 OR r.estado_contable IN ('TRAN', 'Contabilizada'))
                """, (local, fecha))
                tran_data = cur.fetchone()
                tran_total = float(tran_data['tran_total']) if tran_data and tran_data['tran_total'] else 0

                # Obtener monto real contabilizado (suma de tesoreria_recibido)
                cur.execute("""
                    SELECT SUM(monto_real) as real_total
                    FROM tesoreria_recibido
                    WHERE local = %s
                      AND DATE(fecha_retiro) = %s
                """, (local, fecha))
                real_data = cur.fetchone()
                real_total = float(real_data['real_total']) if real_data and real_data['real_total'] else 0

                diferencia = real_total - tran_total

                # Guardar indexado por fecha_label para acceso fácil en frontend
                datos_por_local[local][fecha_label] = {
                    'tran': tran_total,
                    'real': real_total,
                    'diferencia': diferencia
                }

            # Calcular "Saldo anterior" (remesas ANTERIORES al día anterior - acumulado histórico)
            # Si hoy es 13/01, muestra remesas anteriores a 12/01 en estado 'Local' (no retiradas)
            # IMPORTANTE: Solo remesas en ARS (excluye USD)
            fecha_ayer = hoy - timedelta(days=1)
            cur.execute("""
                SELECT SUM(monto) as saldo_historico
                FROM remesas_trns
                WHERE local = %s
                  AND DATE(fecha) < %s
                  AND estado_contable = 'Local'
                  AND retirada = 0
                  AND (divisa IS NULL OR divisa = '' OR divisa = 'ARS')
            """, (local, fecha_ayer))
            saldo_anterior_data = cur.fetchone()
            datos_por_local[local]['saldo_anterior'] = float(saldo_anterior_data['saldo_historico']) if saldo_anterior_data and saldo_anterior_data['saldo_historico'] else 0

            # Calcular "Saldo a retirar" (remesas del DÍA ANTERIOR no retiradas)
            # Si hoy es 13/01, muestra remesas de 12/01 en estado 'Local' (físicamente en el local)
            # IMPORTANTE: Solo remesas en ARS (excluye USD)
            cur.execute("""
                SELECT SUM(monto) as saldo_pendiente
                FROM remesas_trns
                WHERE local = %s
                  AND DATE(fecha) = %s
                  AND estado_contable = 'Local'
                  AND retirada = 0
                  AND (divisa IS NULL OR divisa = '' OR divisa = 'ARS')
            """, (local, fecha_ayer))
            saldo_data = cur.fetchone()
            datos_por_local[local]['saldo_a_retirar'] = float(saldo_data['saldo_pendiente']) if saldo_data and saldo_data['saldo_pendiente'] else 0

        # Calcular "No Enviados" (remesas en estado 'Local', ordenadas por relevancia)
        # IMPORTANTE: Solo remesas en ARS (excluye USD)
        cur.execute("""
            SELECT
                local,
                fecha as fecha_caja,
                monto,
                DATEDIFF(CURDATE(), fecha) as dias_transcurridos,
                (monto * (DATEDIFF(CURDATE(), fecha) + 1)) as relevancia
            FROM remesas_trns
            WHERE estado_contable = 'Local'
              AND retirada = 0
              AND (divisa IS NULL OR divisa = '' OR divisa = 'ARS')
            ORDER BY relevancia DESC
            LIMIT 50
        """)
        no_enviados = cur.fetchall()

        # Convertir fechas a string
        for item in no_enviados:
            if item.get('fecha_caja'):
                item['fecha_caja'] = item['fecha_caja'].isoformat()

        cur.close()
        conn.close()

        return jsonify(
            success=True,
            es_lunes=es_lunes,
            fechas=fecha_labels,
            fechas_full=[f.strftime('%Y-%m-%d') for f in fechas],
            segmentos=segmentos,
            datos=datos_por_local,
            no_enviados=no_enviados
        )

    except Exception as e:
        print(f"❌ ERROR resumen-por-local: {e}")
        import traceback
        traceback.print_exc()
        return jsonify(success=False, msg=str(e)), 500


@app.route('/api/tesoreria/resumen-por-local-usd', methods=['GET'])
@login_required
@role_min_required(4)  # Solo Tesoreros (nivel 4+) y admin_tesoreria
def api_tesoreria_resumen_por_local_usd():
    """
    Reporte de tesorería USD - Similar a resumen-por-local pero:
    - Solo muestra remesas en USD (divisa='USD')
    - Los montos se muestran en USD (monto_usd)
    - Incluye cotización promedio
    - Calcula diferencias en USD
    """
    from datetime import datetime, timedelta

    try:
        conn = get_db_connection()
        cur = conn.cursor(dictionary=True)

        # Obtener fecha del parámetro o usar fecha actual
        fecha_param = request.args.get('fecha')
        if fecha_param:
            try:
                hoy = datetime.strptime(fecha_param, '%Y-%m-%d').date()
            except:
                hoy = datetime.now().date()
        else:
            hoy = datetime.now().date()

        es_lunes = hoy.weekday() == 0  # 0 = Lunes

        # Determinar fechas a mostrar
        if es_lunes:
            viernes = hoy - timedelta(days=3)
            sabado = hoy - timedelta(days=2)
            domingo = hoy - timedelta(days=1)
            fechas = [viernes, sabado, domingo]
            fecha_labels = [
                viernes.strftime('%d/%m'),
                sabado.strftime('%d/%m'),
                domingo.strftime('%d/%m')
            ]
        else:
            fechas = [hoy]
            fecha_labels = [hoy.strftime('%d/%m')]

        # Obtener todos los locales activos
        cur.execute("SELECT DISTINCT local FROM locales ORDER BY local")
        todos_locales = [r['local'] for r in cur.fetchall() if r['local']]

        # Definir segmentos
        segmento2 = ['Nómade', 'Polo House']
        segmento3 = ['Narda Sucre']
        segmento1 = [l for l in todos_locales if l not in segmento2 and l not in segmento3]

        segmentos = [
            {'nombre': 'Principal', 'locales': segmento1},
            {'nombre': 'Segmento 2', 'locales': segmento2},
            {'nombre': 'Narda Sucre', 'locales': segmento3}
        ]

        datos_por_local = {}

        for local in todos_locales:
            datos_por_local[local] = {
                'saldo_anterior': 0,
                'saldo_a_retirar': 0
            }

            for idx, fecha in enumerate(fechas):
                fecha_label = fecha_labels[idx]

                # Remesas USD retiradas en esta fecha (teórico en USD)
                cur.execute("""
                    SELECT
                        SUM(r.monto_usd) as tran_total_usd,
                        AVG(r.cotizacion_divisa) as cotizacion_promedio,
                        COUNT(*) as cantidad_tran
                    FROM remesas_trns r
                    WHERE r.local = %s
                      AND DATE(r.fecha_retirada) = %s
                      AND r.divisa = 'USD'
                      AND (r.retirada = 1 OR r.estado_contable IN ('TRAN', 'Contabilizada'))
                """, (local, fecha))
                tran_data = cur.fetchone()
                tran_total_usd = float(tran_data['tran_total_usd']) if tran_data and tran_data['tran_total_usd'] else 0
                cotizacion_promedio = float(tran_data['cotizacion_promedio']) if tran_data and tran_data['cotizacion_promedio'] else 0

                # TODO: En el futuro, si tesorería registra montos reales en USD,
                # agregar query a tabla tesoreria_recibido_usd (a crear)
                # Por ahora, real_total_usd = 0
                real_total_usd = 0

                diferencia = real_total_usd - tran_total_usd

                datos_por_local[local][fecha_label] = {
                    'tran': tran_total_usd,
                    'real': real_total_usd,
                    'diferencia': diferencia,
                    'cotizacion': cotizacion_promedio
                }

            # Saldo anterior (remesas USD anteriores al día anterior en estado Local)
            fecha_ayer = hoy - timedelta(days=1)
            cur.execute("""
                SELECT SUM(monto_usd) as saldo_historico_usd
                FROM remesas_trns
                WHERE local = %s
                  AND DATE(fecha) < %s
                  AND divisa = 'USD'
                  AND estado_contable = 'Local'
                  AND retirada = 0
            """, (local, fecha_ayer))
            saldo_anterior_data = cur.fetchone()
            datos_por_local[local]['saldo_anterior'] = float(saldo_anterior_data['saldo_historico_usd']) if saldo_anterior_data and saldo_anterior_data['saldo_historico_usd'] else 0

            # Saldo a retirar (remesas USD del día anterior en estado Local)
            cur.execute("""
                SELECT SUM(monto_usd) as saldo_pendiente_usd
                FROM remesas_trns
                WHERE local = %s
                  AND DATE(fecha) = %s
                  AND divisa = 'USD'
                  AND estado_contable = 'Local'
                  AND retirada = 0
            """, (local, fecha_ayer))
            saldo_data = cur.fetchone()
            datos_por_local[local]['saldo_a_retirar'] = float(saldo_data['saldo_pendiente_usd']) if saldo_data and saldo_data['saldo_pendiente_usd'] else 0

        # No Enviados (remesas USD en estado Local)
        cur.execute("""
            SELECT
                local,
                fecha as fecha_caja,
                monto_usd as monto,
                cotizacion_divisa,
                DATEDIFF(CURDATE(), fecha) as dias_transcurridos,
                (monto_usd * (DATEDIFF(CURDATE(), fecha) + 1)) as relevancia
            FROM remesas_trns
            WHERE divisa = 'USD'
              AND estado_contable = 'Local'
              AND retirada = 0
            ORDER BY relevancia DESC
            LIMIT 50
        """)
        no_enviados = cur.fetchall()

        # Convertir fechas a string
        for item in no_enviados:
            if item.get('fecha_caja'):
                item['fecha_caja'] = item['fecha_caja'].isoformat()

        cur.close()
        conn.close()

        return jsonify(
            success=True,
            es_lunes=es_lunes,
            fechas=fecha_labels,
            fechas_full=[f.strftime('%Y-%m-%d') for f in fechas],
            segmentos=segmentos,
            datos=datos_por_local,
            no_enviados=no_enviados
        )

    except Exception as e:
        print(f"❌ ERROR resumen-por-local-usd: {e}")
        import traceback
        traceback.print_exc()
        return jsonify(success=False, msg=str(e)), 500


# NUEVO: Endpoint para registrar monto real recibido por tesorería
@app.route("/api/tesoreria/registrar-recibido", methods=['POST'])
@login_required
@role_min_required(3)  # Auditores (3+) y Tesorería (7+)
def registrar_monto_recibido():
    """
    Permite a tesorería registrar el monto real recibido para un local y fecha.

    Body JSON:
    {
        "local": "Fabric Sushi",
        "fecha_retiro": "2025-01-15",
        "monto_teorico": 1800,
        "monto_real": 1700,
        "observaciones": "Faltaban $100, se está investigando"
    }
    """
    data = request.get_json() or {}

    local = data.get('local', '').strip()
    fecha_retiro_str = data.get('fecha_retiro', '').strip()
    monto_teorico = data.get('monto_teorico', 0)
    monto_real = data.get('monto_real', 0)
    observaciones = data.get('observaciones', '').strip()

    if not local:
        return jsonify(success=False, msg="El local es requerido"), 400

    if not fecha_retiro_str:
        return jsonify(success=False, msg="La fecha de retiro es requerida"), 400

    try:
        fecha_retiro = datetime.strptime(fecha_retiro_str, "%Y-%m-%d").date()
    except Exception:
        return jsonify(success=False, msg="Formato de fecha inválido (usar YYYY-MM-DD)"), 400

    try:
        monto_real = float(monto_real)
        monto_teorico = float(monto_teorico)
    except Exception:
        return jsonify(success=False, msg="Los montos deben ser numéricos"), 400

    if monto_real < 0:
        return jsonify(success=False, msg="El monto real no puede ser negativo"), 400

    conn = get_db_connection()
    cur = conn.cursor()

    try:
        username = session.get('username', 'SYSTEM')

        # Calcular diferencia y estado
        diferencia = monto_teorico - monto_real

        # Determinar estado automáticamente
        if monto_real > 0:
            if abs(diferencia) > 100:
                estado = 'con_diferencia'
            else:
                estado = 'recibido'
        else:
            estado = 'en_transito'

        # Insertar o actualizar registro de tesorería
        # NOTA: 'diferencia' es una columna generada, no la insertamos manualmente
        cur.execute("""
            INSERT INTO tesoreria_recibido
                (local, fecha_retiro, monto_teorico, monto_real, estado, observaciones, registrado_por, registrado_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, NOW())
            ON DUPLICATE KEY UPDATE
                monto_real = VALUES(monto_real),
                monto_teorico = VALUES(monto_teorico),
                estado = VALUES(estado),
                observaciones = VALUES(observaciones),
                registrado_por = VALUES(registrado_por),
                registrado_at = NOW()
        """, (local, fecha_retiro, monto_teorico, monto_real, estado, observaciones, username))

        conn.commit()

        # Obtener el registro actualizado para devolver
        cur.execute("""
            SELECT local, fecha_retiro, monto_teorico, monto_real, diferencia, estado, observaciones
            FROM tesoreria_recibido
            WHERE local = %s AND fecha_retiro = %s
        """, (local, fecha_retiro))

        row = cur.fetchone()

        # Registrar en auditoría
        registrar_auditoria(
            conn=conn,
            accion='INSERT_UPDATE',
            tabla='tesoreria_recibido',
            registro_id=f"{local}_{fecha_retiro}",
            datos_anteriores={},
            datos_nuevos={
                'local': local,
                'fecha_retiro': fecha_retiro_str,
                'monto_teorico': monto_teorico,
                'monto_real': monto_real,
                'diferencia': monto_teorico - monto_real,
                'observaciones': observaciones
            },
            descripcion=f"Tesorería registró monto real recibido - Local: {local}, Fecha: {fecha_retiro_str}, Teórico: ${monto_teorico}, Real: ${monto_real}"
        )

        return jsonify(
            success=True,
            msg="Monto recibido registrado correctamente",
            data={
                'local': row[0],
                'fecha_retiro': row[1].isoformat() if row[1] else None,
                'monto_teorico': float(row[2]),
                'monto_real': float(row[3]),
                'diferencia': float(row[4]),
                'estado': row[5],
                'observaciones': row[6]
            }
        )
    except Exception as e:
        conn.rollback()
        return jsonify(success=False, msg=f"Error al registrar: {str(e)}"), 500
    finally:
        cur.close()
        conn.close()

# Excel (XLSX) con estilo
@app.route("/api/reportes/remesas.xlsx")
@login_required
def api_reportes_remesas_xlsx():
    f = request.args.get("fecha")
    try:
        fecha_sel = datetime.strptime(f, "%Y-%m-%d").date() if f else date.today()
    except Exception:
        return "fecha inválida", 400

    data = _build_remesas_report(fecha_sel)

    wb = Workbook()
    ws = wb.active
    ws.title = "Remesas"

    # Estilos
    header_fill = PatternFill("solid", fgColor="EFEFEF")
    ap_fill     = PatternFill("solid", fgColor="D9D9D9")
    bold        = Font(bold=True)
    center      = Alignment(horizontal="center", vertical="center")
    right       = Alignment(horizontal="right", vertical="center")
    border = Border(left=Side(style="thin"), right=Side(style="thin"),
                    top=Side(style="thin"), bottom=Side(style="thin"))

    # Cabeceras - Nueva estructura simple
    headers = [
        "Fecha de Retiro",
        "Local",
        "Remesas del Día",
        "Remesas Fechas Anteriores",
        "Total Teórico a Recibir"
    ]

    ws.append(headers)

    # Header style
    for col, _ in enumerate(headers, start=1):
        c = ws.cell(row=1, column=col)
        c.font = bold
        c.alignment = center
        c.fill = header_fill
        c.border = border

    # Filas
    for r in data["rows"]:
        ws.append([
            datetime.strptime(r["fecha"], "%Y-%m-%d").strftime("%d/%m/%Y"),
            r["local"],
            r["remesas_del_dia"],
            r["remesas_anteriores"],
            r["total_teorico"]
        ])

    # Formato numérico y bordes
    num_fmt = '#,##0.00'
    for row in ws.iter_rows(min_row=2, max_row=ws.max_row, min_col=1, max_col=len(headers)):
        for idx, cell in enumerate(row, start=1):
            cell.border = border
            if idx >= 3:  # columnas numéricas
                cell.number_format = num_fmt
                cell.alignment = right

    # Sombrear columna de Total Teórico (última columna)
    total_col = len(headers)
    for r in range(2, ws.max_row + 1):
        ws.cell(r, total_col).fill = ap_fill

    # Totales
    ws.append([])
    totals_row = ws.max_row + 1
    tot = data["totals"]
    ws.append([
        "TOTAL GENERAL", "",
        tot["remesas_del_dia"],
        tot["remesas_anteriores"],
        tot["total_teorico"]
    ])

    for col in range(1, len(headers)+1):
        c = ws.cell(row=totals_row, column=col)
        c.font = bold
        c.border = border
        if col >= 3:  # num
            c.number_format = num_fmt
            c.alignment = right
        if headers[col-1] in ("Total FDS","Ap Proyectada"):
            c.fill = ap_fill

    # Anchos
    col_widths = {
        1: 12,  # Fecha Sello
        2: 26,  # Locales
    }
    for i in range(3, len(headers)+1):
        col_widths[i] = 16
    for col, w in col_widths.items():
        ws.column_dimensions[get_column_letter(col)].width = w

    ws.freeze_panes = "A2"

    # Salida
    bio = BytesIO()
    wb.save(bio)
    bio.seek(0)
    fname = f"reporte_remesas_{fecha_sel.isoformat()}.xlsx"
    return send_file(bio, as_attachment=True,
                     download_name=fname,
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")





## REGISTRO Y LOGIN NUEVO ________________________________

# utils_auth.py (o dentro de app.py si preferís archivo único)
# --- imports necesarios ---
import uuid, bcrypt
from datetime import datetime
from flask import render_template, request, jsonify, session
from functools import wraps
from mysql.connector import Error

# ---------- Decoradores mínimos ----------

# ---------- (Re)usar la función create_user ----------
def create_user(username, password_plain, role_name, local, society, pages_slugs, status='active', locales=None):
    """
    Crea usuario, asegura pages y relaciones. Devuelve dict con {user_id}

    Args:
        locales: Lista de locales para asignar al usuario (opcional).
                 Si se proporciona, se insertan en user_locales.
                 Si no, se usa el local principal.
    """
    user_id = str(uuid.uuid4())
    pw_hash = bcrypt.hashpw(password_plain.encode('utf-8'), bcrypt.gensalt()).decode('utf-8')

    conn = get_db_connection()
    try:
        cur = conn.cursor()

        # Verificar username único
        cur.execute("SELECT 1 FROM users WHERE username=%s", (username,))
        if cur.fetchone():
            raise ValueError("El usuario ya existe")

        # Role
        cur.execute("SELECT id FROM roles WHERE name=%s", (role_name,))
        row = cur.fetchone()
        if not row:
            raise ValueError(f"Rol '{role_name}' no existe (cajero|encargado|auditor|jefe_auditor|admin_anticipos)")
        role_id = row[0]

        # Insert user
        cur.execute("""
            INSERT INTO users (id, username, password, role_id, local, society, status, created_at)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
        """, (user_id, username, pw_hash, role_id, local, society, status, datetime.now().strftime('%Y-%m-%d %H:%M:%S')))

        # NUEVO: Insertar locales en user_locales si se proporcionan
        if locales and len(locales) > 0:
            for loc in locales:
                loc_trimmed = loc.strip()
                if loc_trimmed:
                    cur.execute("""
                        INSERT INTO user_locales (user_id, local)
                        VALUES (%s, %s)
                        ON DUPLICATE KEY UPDATE user_id=user_id
                    """, (user_id, loc_trimmed))
        else:
            # Si no se proporcionan locales, insertar solo el local principal
            cur.execute("""
                INSERT INTO user_locales (user_id, local)
                VALUES (%s, %s)
                ON DUPLICATE KEY UPDATE user_id=user_id
            """, (user_id, local))

        # Asegurar páginas y vincular
        for slug in pages_slugs:
            cur.execute("INSERT IGNORE INTO pages (slug) VALUES (%s)", (slug,))
            conn.commit()
            cur.execute("SELECT id FROM pages WHERE slug=%s", (slug,))
            pid = cur.fetchone()[0]
            cur.execute("INSERT IGNORE INTO user_pages (user_id, page_id) VALUES (%s,%s)", (user_id, pid))

        conn.commit()
        return {"user_id": user_id}
    except ValueError as ve:
        conn.rollback()
        raise ve
    except Error as e:
        conn.rollback()
        raise e
    finally:
        conn.close()

# ---------- UI: página de creación ----------
@app.route('/admin/create-user', methods=['GET'])
@login_required
@role_min_required(2)  # Encargado (2) o Auditor (3)
def ui_create_user():
    return render_template('create_user.html')

# ---------- API: crear usuario ----------
@app.route('/api/users', methods=['POST'])
@login_required
@role_min_required(2)
def api_create_user():
    data = request.get_json(silent=True) or {}
    username = (data.get('username') or '').strip()
    password = (data.get('password') or '')
    role     = (data.get('role') or '').strip()
    status   = (data.get('status') or 'active').strip() or 'active'
    local    = (data.get('local') or '').strip()
    society  = (data.get('society') or '').strip()
    pages    = data.get('pages') or []
    locales  = data.get('locales') or []  # NUEVO: Lista de locales

    # Validaciones base
    if not (username and password and role and local and society):
        return jsonify(success=False, msg='Faltan campos obligatorios'), 400
    if len(password) < 4:
        return jsonify(success=False, msg='La contraseña debe tener al menos 4 caracteres'), 400
    if role not in ('cajero','encargado','auditor','jefe_auditor','admin_anticipos'):
        return jsonify(success=False, msg='Rol inválido'), 400
    if status not in ('active','inactive'):
        return jsonify(success=False, msg='Estado inválido'), 400

    # Sanitizar pages
    pages = [str(p).strip() for p in pages if str(p).strip()]

    # Sanitizar locales
    locales = [str(loc).strip() for loc in locales if str(loc).strip()]

    try:
        out = create_user(username, password, role, local, society, pages, status=status, locales=locales)
        return jsonify(success=True, user_id=out['user_id'])
    except ValueError as ve:
        return jsonify(success=False, msg=str(ve)), 409
    except Error as e:
        return jsonify(success=False, msg=f'Error de base de datos: {e}'), 500
    except Exception as e:
        return jsonify(success=False, msg=f'Error: {e}'), 500


# ---------- Login / Logout ----------

def _fetch_user_by_username(username):
    conn = get_db_connection()
    try:
        cur = conn.cursor(dictionary=True)
        cur.execute("""
            SELECT u.id, u.username, u.password, u.local, u.society, u.status, u.first_login,
                   r.id AS role_id, r.name AS role_name, r.level AS role_level
            FROM users u
            JOIN roles r ON u.role_id = r.id
            WHERE u.username=%s
            LIMIT 1
        """, (username,))
        user = cur.fetchone()
        if not user:
            return None

        # Páginas por ROL (canon)
        cur.execute("""
            SELECT p.slug
            FROM role_pages rp
            JOIN pages p ON p.id = rp.page_id
            WHERE rp.role_id=%s
        """, (user['role_id'],))
        role_pages = {row['slug'] for row in cur.fetchall()}

        # (Opcional) extras por usuario — si no querés extras, dejá user_pages = set()
        cur.execute("""
            SELECT p.slug
            FROM user_pages up
            JOIN pages p ON up.page_id = p.id
            WHERE up.user_id=%s
        """, (user['id'],))
        user_pages = {row['slug'] for row in cur.fetchall()}

        user['pages'] = sorted(role_pages | user_pages)  # rol ∪ extras
        return user
    finally:
        conn.close()


def _update_last_access(user_id):
    conn = get_db_connection()
    try:
        cur = conn.cursor()
        cur.execute("UPDATE users SET last_access=NOW() WHERE id=%s", (user_id,))
        conn.commit()
    finally:
        conn.close()


@app.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'GET':
        nxt = request.args.get('next', '')
        return render_template('login.html', error=None, next=nxt)

    # POST (form tradicional o JSON)
    data = request.form if request.form else (request.get_json(silent=True) or {})
    username = (data.get('username') or '').strip()
    password = (data.get('password') or '').strip()

    user = _fetch_user_by_username(username)

    def _fail(msg='Usuario o contraseña inválidos'):
        if request.form:
            return render_template('login.html', error=msg), 401
        return jsonify(ok=False, msg=msg), 401

    # Verificar que el usuario esté activo
    if not user or user.get('status') != 'active':
        return _fail()

    # LÓGICA ESPECIAL PARA PRIMER LOGIN:
    # Si first_login=FALSE, cualquier contraseña es válida y se guarda como la definitiva
    is_first_login = (user.get('first_login') == 0 or user.get('first_login') == False)

    if is_first_login:
        # Primer login: aceptar cualquier contraseña ingresada y guardarla
        if not password or len(password) < 4:
            return _fail('La contraseña debe tener al menos 4 caracteres')

        # Hashear y guardar la contraseña que el usuario ingresó
        try:
            pw_hash = bcrypt.hashpw(password.encode('utf-8'), bcrypt.gensalt()).decode('utf-8')
            conn = get_db_connection()
            cur = conn.cursor()
            cur.execute("""
                UPDATE users
                SET password=%s, first_login=TRUE
                WHERE id=%s
            """, (pw_hash, user['id']))
            conn.commit()
            cur.close()
            conn.close()
        except Exception as e:
            return _fail(f'Error al guardar contraseña: {str(e)}')
    else:
        # Login normal: verificar contraseña
        try:
            hashed = (user.get('password') or '').encode('utf-8')
            if not bcrypt.checkpw(password.encode('utf-8'), hashed):
                return _fail()
        except Exception:
            return _fail()

    # Sesión (mismas claves que usa tu app)
    session.clear()
    session.permanent     = True  # Usar PERMANENT_SESSION_LIFETIME configurado
    session['user_id']    = user['id']
    session['username']   = user['username']
    session['local']      = user.get('local')
    session['society']    = user.get('society')
    session['role']       = user.get('role_name')                 # 'cajero'|'encargado'|'auditor'|'jefe_auditor'
    session['role_level'] = int(user.get('role_level') or 1)      # 1|2|3|4
    session['pages']      = user.get('pages') or []

    # NUEVO: Cargar locales disponibles para el usuario
    user_locales = get_user_locales(user['id'])
    session['available_locales'] = user_locales  # Lista de locales

    # Si el usuario tiene múltiples locales, usar el primero como default
    if user_locales:
        session['local'] = user_locales[0]

    _update_last_access(user['id'])

    # Si vino por HTML -> redirigir respetando next y rol
    if request.form:
        return redirect_after_login()

    # Si vino por API -> sugerir destino
    return jsonify(ok=True, redirect=route_for_current_role())


@app.route('/primer-login')
@login_required
def primer_login():
    """Página para cambiar contraseña en el primer login"""
    return render_template('primer_login.html')


@app.route('/logout')
def logout():
    session.clear()
    return redirect(url_for('login'))


## __________________________ FIN LOGIN NUEVO ________________________








## ____________ endpoints nivel 2 ______________________

# === ruta nueva (Nivel 2) ===
@app.route('/encargado', endpoint='carga_datos_encargado')
@role_min_required(2)  # encargado+ crea usuarios
@login_required
def carga_datos_encargado():
    # seguridad de acceso por rol: mínimo 2
    if get_user_level() < 2:
        return jsonify(success=False, msg='Acceso sólo para nivel 2+'), 403

    local = session.get('local')
    conn = get_db_connection()
    cur  = conn.cursor()

    # cajas disponibles para el local
    cur.execute("SELECT cantidad_cajas FROM locales WHERE local = %s LIMIT 1", (local,))
    row = cur.fetchone()
    cantidad_cajas = row[0] if row else 1

    # turnos habilitados
    cur.execute("SELECT turnos FROM locales WHERE local = %s", (local,))
    turnos = [r[0] for r in cur.fetchall()] or ['UNI']

    cur.close(); conn.close()

    # Obtener fecha actual para limitar el datepicker
    today = datetime.now().strftime('%Y-%m-%d')

    # Renderiza copia del index (tu HTML clon)
    return render_template('index_encargado.html',
                           cantidad_cajas=cantidad_cajas,
                           turnos=turnos,
                           role_level=get_user_level(),
                           today=today)













def get_turnos_del_dia(conn, local: str, fecha):
    """
    Devuelve la lista de turnos existentes para (local, fecha).
    Fuente principal: cajas_estado. Si no hay, intenta ver en tablas operativas.
    """
    f = _normalize_fecha(fecha)
    cur = conn.cursor()
    turnos = set()

    # Fuente principal: cajas_estado (más confiable para cierres)
    cur.execute("""
        SELECT DISTINCT turno
          FROM cajas_estado
         WHERE local=%s AND DATE(fecha_operacion)=%s
           AND turno IS NOT NULL AND turno <> ''
    """, (local, f))
    for (t,) in cur.fetchall() or []:
        turnos.add(str(t))

    # Fallbacks por si no hay filas en cajas_estado (raro pero posible)
    if not turnos:
        tablas = [
            ("remesas_trns",     "fecha"),
            ("tarjetas_trns",    "fecha"),
            ("mercadopago_trns", "fecha"),
            ("gastos_trns",      "fecha"),
            ("rappi_trns",       "fecha"),
            ("pedidosya_trns",   "fecha"),
            ("ventas_base",      "fecha"),
            ("ventas_z",         "fecha"),
            ("tips_tarjetas",    "fecha"),
        ]
        for tabla, col_fecha in tablas:
            try:
                cur.execute(f"""
                    SELECT DISTINCT turno
                      FROM {tabla}
                     WHERE local=%s AND DATE({col_fecha})=%s
                       AND turno IS NOT NULL AND turno <> ''
                """, (local, f))
                for (t,) in cur.fetchall() or []:
                    turnos.add(str(t))
            except Exception:
                # Si alguna tabla no existe / no tiene turno en tu entorno, la salteamos
                pass

    cur.close()
    return sorted(turnos)
def create_snapshot_for_local_by_day(conn, local: str, fecha, made_by: str):
    """
    Genera snapshots por CADA turno existente en el día.
    Usa la función ya existente: create_snapshot_for_local(conn, local, fecha, turno, made_by)
    """
    f = _normalize_fecha(fecha)
    turnos = get_turnos_del_dia(conn, local, f)

    # Si no detectamos turnos, igualmente intentamos con uno "UNI" (por si tu operación es de turno único)
    if not turnos:
        turnos = ["UNI"]

    for turno in turnos:
        # Tu función ya existente; no la reescribimos
        create_snapshot_for_local(conn, local, f, turno, made_by=made_by)



def _validar_imagenes_antes_cierre_local(conn, local, fecha):
    """
    Valida que para cada caja/turno que tenga datos cargados,
    exista al menos una imagen adjuntada en la pestaña correspondiente.

    NOTA: Rappi y PedidosYa NO son obligatorios (a veces no hay).

    Retorna (ok: bool, msg: str, faltantes: list)
    """
    cur = conn.cursor(dictionary=True)
    f = _normalize_fecha(fecha)
    faltantes = []

    try:
        # Obtener todas las cajas/turnos del local ese día
        cur.execute("""
            SELECT DISTINCT caja, turno
            FROM (
                SELECT caja, turno FROM remesas_trns WHERE local=%s AND DATE(fecha)=%s
                UNION
                SELECT caja, turno FROM mercadopago_trns WHERE local=%s AND DATE(fecha)=%s
                UNION
                SELECT caja, turno FROM tarjetas_trns WHERE local=%s AND DATE(fecha)=%s
                UNION
                SELECT caja, turno FROM gastos_trns WHERE local=%s AND DATE(fecha)=%s
                UNION
                SELECT caja, turno FROM facturas_trns WHERE local=%s AND DATE(fecha)=%s
            ) AS all_data
            ORDER BY caja, turno
        """, (local, f) * 5)

        cajas_turnos = cur.fetchall() or []

        # Para cada caja/turno, validar cada pestaña (EXCEPTO rappi y pedidosya)
        for ct in cajas_turnos:
            caja = ct['caja']
            turno = ct['turno']

            # Mapeo: tabla -> config de pestaña
            # IMPORTANTE: Rappi y PedidosYa NO están aquí (no son obligatorios)
            pestanas = {
                'remesas_trns': {'tabs': ['remesas'], 'nombre': 'Remesas'},
                'mercadopago_trns': {'tabs': ['mercadopago'], 'nombre': 'Mercado Pago'},
                'tarjetas_trns': {'tabs': ['tarjetas'], 'nombre': 'Tarjetas'},
                'gastos_trns': {'tabs': ['gastos'], 'nombre': 'Gastos'},
                'facturas_trns': {'tabs': ['ventas_z'], 'nombre': 'Facturas'}
            }

            for tabla, config in pestanas.items():
                # Verificar si hay datos en esta tabla
                cur.execute(f"""
                    SELECT COUNT(*) as cnt
                    FROM {tabla}
                    WHERE local=%s AND caja=%s AND turno=%s AND DATE(fecha)=%s
                """, (local, caja, turno, f))

                row = cur.fetchone()
                tiene_datos = row and row['cnt'] > 0

                if tiene_datos:
                    # Verificar si hay imágenes adjuntadas (buscar con cualquiera de las variaciones del tab)
                    tab_variants = config['tabs']
                    placeholders = ','.join(['%s'] * len(tab_variants))

                    cur.execute(f"""
                        SELECT COUNT(*) as cnt
                        FROM imagenes_adjuntos
                        WHERE tab IN ({placeholders})
                          AND local=%s AND caja=%s AND turno=%s AND DATE(fecha)=%s
                          AND estado='active'
                    """, (*tab_variants, local, caja, turno, f))

                    row_img = cur.fetchone()
                    tiene_imagenes = row_img and row_img['cnt'] > 0

                    if not tiene_imagenes:
                        faltantes.append({
                            'caja': caja,
                            'turno': turno,
                            'pestana': config['nombre'],
                            'tab': tab_variants[0]  # usar el primero como referencia
                        })

        if faltantes:
            # Construir mensaje amigable
            msgs = []
            for f in faltantes:
                msgs.append(f"{f['pestana']} (Caja: {f['caja']}, Turno: {f['turno']})")

            msg = "Falta subir imágenes en:\n• " + "\n• ".join(msgs)
            return False, msg, faltantes

        return True, "", []

    finally:
        cur.close()


## ______________________ ACTUALIZAR OBSERVACIÓN DE DIFERENCIA _______________________
@app.route('/api/actualizar_observacion_diferencia', methods=['POST'])
@login_required
@role_min_required(2)  # Solo nivel 2 (encargado)
def api_actualizar_observacion_diferencia():
    """
    Permite a nivel 2 editar la observación de una diferencia
    SOLO cuando el local está abierto.
    """
    data = request.get_json() or {}
    local = session.get('local')
    fecha = data.get('fecha')
    caja = data.get('caja')
    turno = data.get('turno')
    observacion = data.get('observacion', '').strip()

    if not (local and fecha and caja and turno):
        return jsonify(success=False, msg='Faltan parámetros (local, fecha, caja, turno)'), 400

    f = _normalize_fecha(fecha)
    if not f:
        return jsonify(success=False, msg='Fecha inválida'), 400

    conn = get_db_connection()
    cur = conn.cursor(dictionary=True)

    try:
        # Verificar que el local NO esté cerrado
        cur.execute("""
            SELECT COUNT(*) as cnt
            FROM cierres_locales
            WHERE local=%s AND DATE(fecha)=%s AND estado=0
        """, (local, f))
        row = cur.fetchone()
        if row and row['cnt'] > 0:
            cur.close()
            conn.close()
            return jsonify(success=False, msg='❌ El local está cerrado. No se puede editar la observación.'), 403

        # Actualizar la observación en cajas_estado
        cur.execute("""
            UPDATE cajas_estado
            SET observacion = %s
            WHERE local=%s AND caja=%s AND turno=%s AND DATE(fecha_operacion)=%s
        """, (observacion, local, caja, turno, f))

        conn.commit()
        affected = cur.rowcount

        cur.close()
        conn.close()

        if affected > 0:
            return jsonify(success=True, msg='Observación actualizada')
        else:
            return jsonify(success=False, msg='No se encontró el registro de caja para actualizar'), 404

    except Exception as e:
        try:
            conn.rollback()
        except:
            pass
        try:
            cur.close()
        except:
            pass
        try:
            conn.close()
        except:
            pass
        return jsonify(success=False, msg=str(e)), 500


## ______________________ CIERRE LOCAL _______________________
@app.route('/api/cierre_local', methods=['POST'])
@login_required
@role_min_required(2)  # mínimo L2
def api_cierre_local():
    data  = request.get_json() or {}
    local = (data.get('local') or '').strip() or get_local_param()
    fecha = data.get('fecha')

    if not (local and fecha):
        return jsonify(success=False, msg='falta local/fecha'), 400

    # Un encargado solo puede cerrar sus locales asignados (el body no es confiable).
    lvl = get_user_level()
    if lvl < 3:
        permitidos = session.get('available_locales') or [session.get('local')]
        if local not in permitidos:
            return jsonify(success=False, msg=f"No tenés permisos sobre el local {local}"), 403

    f = _normalize_fecha(fecha)
    if not f:
        return jsonify(success=False, msg='fecha inválida'), 400

    # No se puede cerrar un día que todavía no llegó (hora de Argentina). El cierre
    # de la madrugada corresponde al día anterior, así que fecha <= hoy siempre es válida.
    hoy_ar = datetime.now(pytz.timezone('America/Argentina/Buenos_Aires')).date().isoformat()
    if str(f)[:10] > hoy_ar:
        return jsonify(success=False,
                       msg=f"No se puede cerrar el local para el {str(f)[:10]}: es una fecha futura. Solo se pueden cerrar días hasta hoy ({hoy_ar})."), 400

    conn = get_db_connection()
    cur  = conn.cursor(dictionary=True)
    try:
        # (0) Un local auditado es inmutable; y uno ya cerrado no se vuelve a cerrar
        #     (re-cerrar pisaba closed_by/closed_at y regeneraba los snapshots).
        if is_local_auditado(conn, local, f):
            return jsonify(success=False, msg=f"El local {local} ya está AUDITADO para el {f}: no se puede volver a cerrar."), 409
        if is_local_closed(conn, local, f):
            return jsonify(success=False, msg=f"El local {local} ya está cerrado para el {f}."), 409

        # (1) PRIMERO: Validar que existan imágenes para cada pestaña con datos
        ok_imgs, msg_imgs, faltantes_imgs = _validar_imagenes_antes_cierre_local(conn, local, fecha)
        if not ok_imgs:
            return jsonify(success=False, msg=msg_imgs, faltantes=faltantes_imgs), 400

        # (1.5) Validar que NO haya anticipos pendientes sin consumir
        cur.execute("""
            SELECT
                ar.id, ar.cliente, ar.importe, ar.numero_transaccion,
                ar.observaciones
            FROM anticipos_recibidos ar
            WHERE ar.local = %s
              AND ar.fecha_evento = %s
              AND ar.estado = 'pendiente'
        """, (local, f))
        anticipos_pendientes = cur.fetchall() or []

        if anticipos_pendientes:
            lista_anticipos = []
            for a in anticipos_pendientes:
                cliente = a['cliente']
                importe = f"${a['importe']:,.2f}".replace(',', '.')
                lista_anticipos.append(f"{cliente} ({importe})")

            msg_anticipos = (f"No se puede cerrar el local: hay {len(anticipos_pendientes)} anticipo(s) sin consumir:\n" +
                           "\n".join(f"• {ant}" for ant in lista_anticipos))
            return jsonify(success=False, msg=msg_anticipos, anticipos_pendientes=anticipos_pendientes), 400

        # (2) SEGUNDO: Verificar que TODAS las cajas estén cerradas (estado=0)
        # Obtener todas las cajas/turnos que tienen datos ese día
        cur.execute("""
            SELECT DISTINCT caja, turno
            FROM (
                SELECT caja, turno FROM ventas_trns WHERE local=%s AND DATE(fecha)=%s
                UNION
                SELECT caja, turno FROM remesas_trns WHERE local=%s AND DATE(fecha)=%s
                UNION
                SELECT caja, turno FROM tarjetas_trns WHERE local=%s AND DATE(fecha)=%s
                UNION
                SELECT caja, turno FROM mercadopago_trns WHERE local=%s AND DATE(fecha)=%s
            ) AS todas_cajas
            ORDER BY caja, turno
        """, (local, f, local, f, local, f, local, f))
        cajas_con_datos = cur.fetchall() or []

        # Verificar cuáles están cerradas
        cajas_sin_cerrar = []
        for row in cajas_con_datos:
            caja = row['caja']
            turno = row['turno']

            # Verificar si existe un cierre para esta caja/turno
            cur.execute("""
                SELECT estado
                FROM cajas_estado
                WHERE local=%s AND caja=%s AND turno=%s AND DATE(fecha_operacion)=%s
                ORDER BY id DESC
                LIMIT 1
            """, (local, caja, turno, f))
            cierre = cur.fetchone()

            # Si no existe cierre o está abierta (estado=1), agregarla a la lista
            if not cierre or cierre['estado'] == 1:
                cajas_sin_cerrar.append(f"{caja} - {turno}")

        if cajas_sin_cerrar:
            msg = f"Todas las cajas deben estar cerradas antes de cerrar el local. Faltan cerrar: {', '.join(cajas_sin_cerrar)}"
            return jsonify(success=False, msg=msg, cajas_sin_cerrar=cajas_sin_cerrar), 409

        # (2) Marcar/crear cierre de local (sin columna turno)
        cur.execute("""
          INSERT INTO cierres_locales (local, fecha, estado, closed_by, closed_at)
          VALUES (%s,%s,0,%s,NOW())
          ON DUPLICATE KEY UPDATE
            estado=VALUES(estado),
            closed_by=VALUES(closed_by),
            closed_at=VALUES(closed_at)
        """, (local, f, session.get('username')))

        # (3) Pasar estado='ok' en todas las tablas operativas del día (sin turno)
        updates = [
          ("remesas_trns",     "UPDATE remesas_trns     SET estado='ok' WHERE local=%s AND DATE(fecha)=%s"),
          ("mercadopago_trns", "UPDATE mercadopago_trns SET estado='ok' WHERE local=%s AND DATE(fecha)=%s"),
          ("tarjetas_trns",    "UPDATE tarjetas_trns    SET estado='ok' WHERE local=%s AND DATE(fecha)=%s"),
          ("gastos_trns",      "UPDATE gastos_trns      SET estado='ok' WHERE local=%s AND DATE(fecha)=%s"),
          ("rappi_trns",       "UPDATE rappi_trns       SET estado='ok' WHERE local=%s AND DATE(fecha)=%s"),
          ("pedidosya_trns",   "UPDATE pedidosya_trns   SET estado='ok' WHERE local=%s AND DATE(fecha)=%s"),
          ("ventas_base",      "UPDATE ventas_base      SET estado='ok' WHERE local=%s AND DATE(fecha)=%s"),
          ("ventas_z",         "UPDATE ventas_z         SET estado='ok' WHERE local=%s AND DATE(fecha)=%s"),
          ("tips_tarjetas",    "UPDATE tips_tarjetas    SET estado='ok' WHERE local=%s AND DATE(fecha)=%s"),
        ]
        for _, sql in updates:
            try:
                cur.execute(sql, (local, f))
            except Exception:
                # Por si tenés alguna tabla aún no creada en todos los entornos
                pass

        # (4) Congelar snapshot por CADA turno del día (usa tu función existente con 'turno')
        create_snapshot_for_local_by_day(conn, local, f, made_by=session.get('username'))

        conn.commit()
        return jsonify(success=True, local=local, fecha=str(f),
                       msg=f"Cierre del local {local} ({f}) confirmado y snapshots por turno creados")
    except Exception as e:
        conn.rollback()
        print("❌ cierre_local:", e)
        return jsonify(success=False, msg=str(e)), 500
    finally:
        try: cur.close()
        except: ...
        try: conn.close()
        except: ...


## ______________________ MARCAR COMO AUDITADO _______________________
@app.route('/api/marcar_auditado', methods=['POST'])
@login_required
@role_min_required(3)  # solo auditor (L3+)
def api_marcar_auditado():
    """
    Marca un local como auditado para una fecha específica.
    El local debe estar cerrado para poder ser marcado como auditado.
    Una vez auditado, el local se vuelve inmutable (nadie puede editar).
    """
    data = request.get_json() or {}
    # Para auditores: usar local del body, sino usar get_local_param()
    local = data.get('local') or get_local_param()
    fecha = data.get('fecha')
    observaciones = data.get('observaciones', '')

    if not (local and fecha):
        return jsonify(success=False, msg='Faltan parámetros: local y fecha son requeridos'), 400

    f = _normalize_fecha(fecha)
    if not f:
        return jsonify(success=False, msg='Fecha inválida (formato esperado YYYY-MM-DD)'), 400

    conn = get_db_connection()
    cur = conn.cursor(dictionary=True)
    try:
        # Verificar que el local esté cerrado
        cur.execute("""
            SELECT estado FROM cierres_locales
            WHERE local=%s AND DATE(fecha)=%s
        """, (local, f))
        row = cur.fetchone()

        if not row:
            cur.close()
            conn.close()
            return jsonify(success=False, msg='El local no está cerrado para esta fecha'), 400

        if row['estado'] != 0:
            cur.close()
            conn.close()
            return jsonify(success=False, msg='El local debe estar cerrado (estado=0) para ser auditado'), 400

        # Verificar si ya está auditado
        cur.execute("""
            SELECT id FROM locales_auditados
            WHERE local=%s AND DATE(fecha)=%s
        """, (local, f))

        if cur.fetchone():
            cur.close()
            conn.close()
            return jsonify(success=False, msg='Este local ya está marcado como auditado'), 409

        # NUEVO: Verificar que no haya anticipos pendientes
        cur.execute("""
            SELECT
                ar.id, ar.cliente, ar.importe, ar.numero_transaccion,
                ar.observaciones
            FROM anticipos_recibidos ar
            WHERE ar.local = %s
              AND ar.fecha_evento = %s
              AND ar.estado = 'pendiente'
        """, (local, f))
        anticipos_pendientes = cur.fetchall() or []

        if anticipos_pendientes:
            cur.close()
            conn.close()
            # Construir mensaje detallado
            msg_anticipos = []
            for ant in anticipos_pendientes:
                msg_anticipos.append(f"• {ant['cliente']} - ${ant['importe']} (ID: {ant['id']})")

            msg = (
                f"❌ No se puede marcar como auditado. Hay {len(anticipos_pendientes)} anticipo(s) sin consumir:\n\n" +
                "\n".join(msg_anticipos) +
                "\n\nDebés consumir o eliminar todos los anticipos antes de auditar."
            )
            return jsonify(
                success=False,
                msg=msg,
                anticipos_pendientes=anticipos_pendientes
            ), 400

        # Marcar como auditado
        cur.execute("""
            INSERT INTO locales_auditados
            (local, fecha, auditado_por, fecha_auditoria, observaciones)
            VALUES (%s, %s, %s, NOW(), %s)
        """, (local, f, session.get('username'), observaciones))

        conn.commit()

        # ========== SINCRONIZACIÓN AUTOMÁTICA CON OPPEN ==========
        # Locales excluidos de la sincronización con Oppen
        LOCALES_SIN_OPPEN = ['Costa7070']

        if local in LOCALES_SIN_OPPEN:
            cur.close()
            conn.close()
            return jsonify(success=True, msg=f"Local {local} marcado como auditado para {f}\nℹ️ Sincronización con Oppen omitida para este local")

        # ---- Control de disparo único: un local+fecha viaja a Oppen UNA sola vez ----
        # El flag sobrevive al des-auditado. Correcciones posteriores van manuales en Oppen.
        try:
            cur_ctl = conn.cursor(dictionary=True)
            cur_ctl.execute("""
                CREATE TABLE IF NOT EXISTS oppen_sync_control (
                  id INT AUTO_INCREMENT PRIMARY KEY,
                  local VARCHAR(120) NOT NULL,
                  fecha DATE NOT NULL,
                  disparado TINYINT(1) NOT NULL DEFAULT 1,
                  primera_ejecucion DATETIME NOT NULL,
                  usuario VARCHAR(120) NULL,
                  UNIQUE KEY uk_local_fecha (local, fecha)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
            """)
            conn.commit()
            cur_ctl.execute("""
                SELECT primera_ejecucion, usuario
                FROM oppen_sync_control
                WHERE local = %s AND fecha = %s AND disparado = 1
                LIMIT 1
            """, (local, f))
            ctl_row = cur_ctl.fetchone()
            cur_ctl.close()
            if ctl_row:
                pe = ctl_row.get('primera_ejecucion')
                pe_str = pe.strftime('%d/%m/%Y %H:%M') if pe else 'fecha desconocida'
                usr = ctl_row.get('usuario') or 'sistema'
                cur.close()
                conn.close()
                return jsonify(
                    success=True,
                    msg=(f"Local {local} marcado como auditado para {f}\n"
                         f"ℹ️ La carga a Oppen NO se reenvió: ya se ejecutó el {pe_str} ({usr}). "
                         f"Los cambios posteriores deben hacerse manualmente en Oppen."),
                    oppen_skipped=True
                )
        except Exception as e_ctl:
            # Si el control falla, mejor NO disparar (evitar duplicados) y avisar
            print(f"⚠️ Error verificando oppen_sync_control: {e_ctl}")
            cur.close()
            conn.close()
            return jsonify(
                success=True,
                msg=(f"Local {local} marcado como auditado para {f}\n"
                     f"⚠️ No se pudo verificar el control de sincronización con Oppen; "
                     f"la carga NO se envió por precaución. Reintentá o avisá a soporte."),
                oppen_skipped=True
            )

        # Enviar facturas a Oppen después de marcar como auditado
        try:
            from modules.oppen_integration import sync_facturas_to_oppen, sync_cuentas_corrientes_to_oppen, sync_recibo_to_oppen

            # PASO 1: Crear facturas A, B y Z
            print(f"🔄 Iniciando sincronización de facturas con Oppen para {local} - {f}...")
            resultado_oppen = sync_facturas_to_oppen(conn, local, f)

            # Construir mensaje de resultado
            msg_base = f"Local {local} marcado como auditado para {f}"

            if resultado_oppen['success']:
                if resultado_oppen['total'] > 0:
                    msg_oppen = f"\n✅ {resultado_oppen['exitosas']} factura(s) A/B/Z enviada(s) a Oppen exitosamente"
                else:
                    msg_oppen = "\nℹ️ No había facturas para sincronizar con Oppen"
            else:
                msg_oppen = f"\n⚠️ Algunas facturas no pudieron enviarse a Oppen: {resultado_oppen['fallidas']}/{resultado_oppen['total']}"
                if resultado_oppen['errores']:
                    # Mostrar primer error como ejemplo
                    primer_error = resultado_oppen['errores'][0]
                    msg_oppen += f"\nPrimer error: {primer_error.get('error', 'Error desconocido')}"

            # PASO 2: Crear facturas de Cuentas Corrientes
            msg_cc = ""
            resultado_cc = None
            try:
                print(f"🔄 Creando facturas de Cuentas Corrientes en Oppen para {local} - {f}...")
                resultado_cc = sync_cuentas_corrientes_to_oppen(conn, local, f)

                if resultado_cc['total'] > 0:
                    if resultado_cc['success']:
                        msg_cc = f"\n✅ {resultado_cc['exitosas']} factura(s) de Cuentas Corrientes creada(s) en Oppen"
                    else:
                        msg_cc = f"\n⚠️ {resultado_cc['exitosas']}/{resultado_cc['total']} facturas CC creadas (algunas fallaron)"
                        if resultado_cc['errores']:
                            primer_error_cc = resultado_cc['errores'][0]
                            msg_cc += f"\nPrimer error: {primer_error_cc.get('error', 'Error desconocido')}"
                else:
                    msg_cc = "\nℹ️ No había cuentas corrientes para facturar"

            except Exception as e:
                logger.error(f"Error creando facturas CC: {e}")
                msg_cc = f"\n⚠️ Error creando facturas de Cuentas Corrientes: {str(e)}"

            # PASO 3: CREAR RECIBO EN OPPEN
            # Después de crear facturas A/B/Z y Cuentas Corrientes, crear el recibo vinculando las facturas A, B y Z
            # (las Cuentas Corrientes NO se vinculan al recibo porque son tiques individuales)
            msg_recibo = ""
            resultado_recibo = None

            # Crear recibo si hay facturas en Oppen (ya sean nuevas o de corridas anteriores)
            hay_facturas_oppen = False
            try:
                cur_check = conn.cursor()
                cur_check.execute("""
                    SELECT COUNT(*) FROM facturas_trns
                    WHERE local = %s AND DATE(fecha) = %s
                      AND estado = 'ok' AND tipo IN ('A','B','Z')
                      AND sernr_oppen IS NOT NULL
                """, (local, f))
                hay_facturas_oppen = cur_check.fetchone()[0] > 0
                cur_check.close()
            except Exception:
                pass

            if hay_facturas_oppen:
                try:
                    print(f"🔄 Creando recibo en Oppen para {local} - {f}...")
                    resultado_recibo = sync_recibo_to_oppen(conn, local, f)

                    if resultado_recibo['recibo_creado']:
                        msg_recibo = f"\n✅ Recibo creado en Oppen: {resultado_recibo['message']}"
                        if resultado_recibo.get('sernr'):
                            msg_recibo += f" (SerNr: {resultado_recibo['sernr']})"
                            # Guardar SerNr del recibo en locales_auditados
                            try:
                                cur2 = conn.cursor()
                                # Auto-agregar columna si no existe
                                cur2.execute("""
                                    SELECT COUNT(*) FROM INFORMATION_SCHEMA.COLUMNS
                                    WHERE TABLE_SCHEMA = DATABASE()
                                      AND TABLE_NAME = 'locales_auditados'
                                      AND COLUMN_NAME = 'sernr_recibo_oppen'
                                """)
                                if cur2.fetchone()[0] == 0:
                                    cur2.execute("ALTER TABLE locales_auditados ADD COLUMN sernr_recibo_oppen BIGINT NULL")
                                cur2.execute("""
                                    UPDATE locales_auditados
                                    SET sernr_recibo_oppen = %s
                                    WHERE local = %s AND DATE(fecha) = %s
                                """, (resultado_recibo['sernr'], local, f))
                                conn.commit()
                                cur2.close()
                            except Exception as e_recibo:
                                print(f"⚠️ Error guardando SerNr recibo: {e_recibo}")
                    else:
                        msg_recibo = f"\nℹ️ {resultado_recibo['message']}"

                except Exception as e:
                    logger.error(f"Error creando recibo: {e}")
                    msg_recibo = f"\n⚠️ Error creando recibo: {str(e)}"

            # ---- Grabar flag de disparo único si ALGO se creó en Oppen ----
            # Si no se creó nada (ej: instancia caída, auth fallida), no se graba
            # y el próximo "auditar" puede reintentar.
            try:
                algo_creado = (
                    (resultado_oppen or {}).get('exitosas', 0) > 0 or
                    (resultado_cc or {}).get('exitosas', 0) > 0 or
                    bool((resultado_recibo or {}).get('recibo_creado'))
                )
                facturas_pendientes = (
                    (resultado_oppen or {}).get('fallidas', 0) > 0 or
                    not (resultado_oppen or {}).get('success', True)
                ) and not bool((resultado_recibo or {}).get('recibo_creado'))
                if algo_creado and facturas_pendientes:
                    print(f"⚠️ oppen_sync_control: NO se graba el flag para {local} {f}: fallaron facturas y no hay recibo; se puede reintentar auditando de nuevo")
                if algo_creado and not facturas_pendientes:
                    cur_flag = conn.cursor()
                    cur_flag.execute("""
                        INSERT INTO oppen_sync_control (local, fecha, disparado, primera_ejecucion, usuario)
                        VALUES (%s, %s, 1, NOW(), %s)
                        ON DUPLICATE KEY UPDATE disparado = 1
                    """, (local, f, session.get('username')))
                    conn.commit()
                    cur_flag.close()
                    print(f"🔒 oppen_sync_control: flag grabado para {local} {f}")
            except Exception as e_flag:
                print(f"⚠️ Error grabando oppen_sync_control: {e_flag}")

            cur.close()
            conn.close()

            return jsonify(
                success=True,
                msg=msg_base + msg_oppen + msg_cc + msg_recibo,
                oppen_sync=resultado_oppen,
                cc_sync=resultado_cc,
                recibo_sync=resultado_recibo
            )

        except ImportError as e:
            # Si falla la importación del módulo, continuar sin Oppen
            print(f"⚠️ Módulo de Oppen no disponible: {e}")
            cur.close()
            conn.close()
            return jsonify(
                success=True,
                msg=f"Local {local} marcado como auditado para {f} (sincronización con Oppen no disponible)"
            )
        except Exception as e:
            # Si falla Oppen, el local YA ESTÁ AUDITADO (commit ya se hizo)
            # Solo notificamos el error de Oppen
            print(f"❌ Error sincronizando con Oppen: {e}")
            cur.close()
            conn.close()
            return jsonify(
                success=True,
                msg=f"Local {local} marcado como auditado para {f}\n⚠️ Error sincronizando con Oppen: {str(e)}",
                oppen_error=str(e)
            )

    except Exception as e:
        conn.rollback()
        print("❌ marcar_auditado:", e)
        return jsonify(success=False, msg=str(e)), 500
    finally:
        try: cur.close()
        except: ...
        try: conn.close()
        except: ...


@app.route('/api/estado_auditoria', methods=['GET'])
@login_required
def api_estado_auditoria():
    """
    Verifica si un local está auditado para una fecha específica.
    Retorna: { auditado: bool, info: {...} }
    """
    local = get_local_param()
    fecha = request.args.get('fecha')

    if not (local and fecha):
        return jsonify(success=False, msg='Faltan parámetros: local y fecha'), 400

    f = _normalize_fecha(fecha)
    if not f:
        return jsonify(success=False, msg='Fecha inválida'), 400

    conn = get_db_connection()
    cur = conn.cursor(dictionary=True)
    try:
        cur.execute("""
            SELECT id, local, fecha, auditado_por, fecha_auditoria, observaciones
            FROM locales_auditados
            WHERE local=%s AND DATE(fecha)=%s
        """, (local, f))

        row = cur.fetchone()

        if row:
            return jsonify(success=True, auditado=True, info=row)
        else:
            return jsonify(success=True, auditado=False, info=None)

    except Exception as e:
        print("❌ estado_auditoria:", e)
        return jsonify(success=False, msg=str(e)), 500
    finally:
        try: cur.close()
        except: ...
        try: conn.close()
        except: ...


@app.get("/healthz")
def healthz():
    return {"ok": True}, 200

def create_snapshot_for_local(conn, local:str, fecha, turno:str, made_by:str):
    """
    Congela el estado 'aceptado por L2' (lo que hay en tablas operativas
    tras pasar a estado='ok') en tablas snap_* para (local, fecha, turno).
    Idempotente: si existe snapshot, lo reutiliza y repuebla su contenido.
    """
    f = _normalize_fecha(fecha)
    cur = conn.cursor()

    # Cabecera: upsert que preserve el id para reinsertar detalles
    cur.execute("""
        INSERT INTO cierre_snapshots (local, fecha, turno, made_at, made_by)
        VALUES (%s,%s,%s,NOW(),%s)
        ON DUPLICATE KEY UPDATE made_at=VALUES(made_at), made_by=VALUES(made_by)
    """, (local, f, turno, made_by))

    # Obtener id (si ya existía, lo recuperamos)
    cur.execute("SELECT id FROM cierre_snapshots WHERE local=%s AND fecha=%s AND turno=%s",
                (local, f, turno))
    snapshot_id = cur.fetchone()[0]

    # Limpiamos detalles previos de ese snapshot para repoblar
    for tbl in (
        "snap_remesas",
        "snap_tarjetas",
        "snap_mercadopago",
        "snap_ventas",
        "snap_facturas",
        "snap_gastos",
        "snap_rappi",
        "snap_pedidosya",
    ):
        cur.execute(f"DELETE FROM {tbl} WHERE snapshot_id=%s", (snapshot_id,))

    # --- Remesas ---
    cur.execute("""
        INSERT INTO snap_remesas
        (snapshot_id, id_src, usuario, local, caja, turno, fecha, nro_remesa, precinto, monto,
         retirada, retirada_por, fecha_retirada, ult_mod, estado, divisa, monto_usd, cotizacion_divisa, total_conversion)
        SELECT %s, r.id, r.usuario, r.local, r.caja, r.turno, DATE(r.fecha), r.nro_remesa,
               r.precinto, r.monto, r.retirada, r.retirada_por, r.fecha_retirada, r.ult_mod, r.estado,
               r.divisa, r.monto_usd, r.cotizacion_divisa, r.total_conversion
          FROM remesas_trns r
         WHERE r.local=%s AND DATE(r.fecha)=%s AND r.turno=%s
    """, (snapshot_id, local, f, turno))

    # --- Tarjetas ---
    cur.execute("""
        INSERT INTO snap_tarjetas
        (snapshot_id, id_src, usuario, local, caja, turno, fecha, tarjeta, terminal, lote, monto, monto_tip, estado)
        SELECT %s, t.id, t.usuario, t.local, t.caja, t.turno, DATE(t.fecha), t.tarjeta, t.terminal, t.lote, t.monto, t.monto_tip, t.estado
          FROM tarjetas_trns t
         WHERE t.local=%s AND DATE(t.fecha)=%s AND t.turno=%s
    """, (snapshot_id, local, f, turno))

    # --- Mercado Pago ---
    cur.execute("""
        INSERT INTO snap_mercadopago
        (snapshot_id, id_src, usuario, local, caja, turno, fecha, tipo, terminal, comprobante, importe, estado)
        SELECT %s, m.id, m.usuario, m.local, m.caja, m.turno, DATE(m.fecha),
               UPPER(m.tipo), m.terminal, m.comprobante, m.importe, m.estado
          FROM mercadopago_trns m
         WHERE m.local=%s AND DATE(m.fecha)=%s AND m.turno=%s
    """, (snapshot_id, local, f, turno))

    # --- Ventas (base) ---
    cur.execute("""
        INSERT INTO snap_ventas
        (snapshot_id, id_src, usuario, local, caja, turno, fecha, venta_total_sistema, estado)
        SELECT %s, v.id, v.usuario, v.local, v.caja, v.turno, DATE(v.fecha), v.venta_total_sistema, v.estado
          FROM ventas_trns v
         WHERE v.local=%s AND DATE(v.fecha)=%s AND v.turno=%s
    """, (snapshot_id, local, f, turno))

    # --- Facturas (Z, A, B, CC) ---
    cur.execute("""
        INSERT INTO snap_facturas
        (snapshot_id, id_src, local, caja, turno, fecha, tipo, punto_venta, nro_factura, monto, estado)
        SELECT %s, f.id, f.local, f.caja, f.turno, DATE(f.fecha), f.tipo, f.punto_venta, f.nro_factura, f.monto, f.estado
          FROM facturas_trns f
         WHERE f.local=%s AND DATE(f.fecha)=%s AND f.turno=%s
    """, (snapshot_id, local, f, turno))

    # --- Gastos ---
    cur.execute("""
        INSERT INTO snap_gastos
        (snapshot_id, id_src, local, caja, turno, fecha, tipo, monto, observaciones, estado)
        SELECT %s, g.id, g.local, g.caja, g.turno, DATE(g.fecha), g.tipo, g.monto, g.observaciones, g.estado
          FROM gastos_trns g
         WHERE g.local=%s AND DATE(g.fecha)=%s AND g.turno=%s
    """, (snapshot_id, local, f, turno))

    # --- Rappi ---
    cur.execute("""
        INSERT INTO snap_rappi
        (snapshot_id, id_src, local, caja, turno, fecha, transaccion, monto, estado)
        SELECT %s, r.id, r.local, r.caja, r.turno, DATE(r.fecha), r.transaccion, r.monto, r.estado
          FROM rappi_trns r
         WHERE r.local=%s AND DATE(r.fecha)=%s AND r.turno=%s
    """, (snapshot_id, local, f, turno))

    # --- PedidosYa ---
    cur.execute("""
        INSERT INTO snap_pedidosya
        (snapshot_id, id_src, local, caja, turno, fecha, transaccion, monto, estado)
        SELECT %s, r.id, r.local, r.caja, r.turno, DATE(r.fecha), r.transaccion, r.monto, r.estado
          FROM pedidosya_trns r
         WHERE r.local=%s AND DATE(r.fecha)=%s AND r.turno=%s
    """, (snapshot_id, local, f, turno))

    cur.close()
    # commit lo hace quien llama



@app.route('/api/fix_html_entities', methods=['POST'])
@login_required
@role_min_required(4)  # Solo Jefe Auditor
def fix_html_entities():
    """
    Endpoint temporal para corregir entidades HTML escapadas en nombres de locales.
    Solo ejecutable por Jefe Auditor.
    """
    import html

    try:
        conn = get_db_connection()
        cur = conn.cursor(dictionary=True)

        # Buscar registros con nombres escapados en cierres_locales
        cur.execute("""
            SELECT DISTINCT local
            FROM cierres_locales
            WHERE local LIKE '%&amp;%'
               OR local LIKE '%&quot;%'
               OR local LIKE '%&lt;%'
               OR local LIKE '%&gt;%'
        """)
        locales_escapados = cur.fetchall()

        fixed_count = 0
        fixed_locales = []

        if locales_escapados:
            for row in locales_escapados:
                local_escapado = row['local']
                local_desescapado = html.unescape(local_escapado)

                if local_escapado != local_desescapado:
                    # Actualizar el registro
                    cur.execute("""
                        UPDATE cierres_locales
                        SET local = %s
                        WHERE local = %s
                    """, (local_desescapado, local_escapado))

                    fixed_count += 1
                    fixed_locales.append({
                        'original': local_escapado,
                        'fixed': local_desescapado
                    })

            conn.commit()

        cur.close()
        conn.close()

        return jsonify({
            'success': True,
            'fixed_count': fixed_count,
            'fixed_locales': fixed_locales,
            'msg': f'✅ {fixed_count} locales actualizados correctamente' if fixed_count > 0 else '✅ No se encontraron locales con HTML escapado'
        })

    except Exception as e:
        print(f"❌ Error en fix_html_entities: {e}")
        import traceback
        traceback.print_exc()
        return jsonify({'success': False, 'msg': f'Error: {str(e)}'}), 500


@app.get("/estado_local")
@login_required
def estado_local():
    # Permitir que el auditor pase 'local' por query string
    local = request.args.get("local") or get_local_param()
    fecha = request.args.get("fecha") or session.get('fecha')

    if not (local and fecha):
        return jsonify(ok=False, msg="Faltan parámetros"), 400

    fecha_normalizada = _normalize_fecha(fecha)
    app.logger.info(f"[estado_local] Consultando: local={local}, fecha={fecha_normalizada}")

    conn = get_db_connection()
    cur = conn.cursor()
    try:
        # Cerrado = existe registro con estado=0
        # Abierto = no existe registro, o existe con estado=1 (reabierto por soporte)
        cur.execute("""
            SELECT closed_by, closed_at
            FROM cierres_locales
            WHERE local=%s AND fecha=%s AND estado=0
            ORDER BY closed_at DESC
            LIMIT 1
        """, (local, fecha_normalizada))
        row = cur.fetchone()

        estado = 0 if row else 1
        cerrado_por = (row[0] if row else None) or None
        cerrado_en = row[1].strftime('%d/%m/%Y %H:%M') if (row and row[1]) else None

        app.logger.info(f"[estado_local] Resultado: estado={estado} ({'CERRADO' if estado == 0 else 'ABIERTO'})")

        return jsonify(ok=True, estado=estado, cerrado_por=cerrado_por, cerrado_en=cerrado_en)
    finally:
        cur.close(); conn.close()


# ===== Info de carga por registro (icono "i" en cada registro) =====
# clave -> (tabla, columna de alta, columna de usuario que cargo, la columna de alta se pisa al editar)
REGISTRO_INFO_TABLAS = {
    'remesas':            ('remesas_trns', 'fecha_creacion', 'usuario', False),
    'tarjetas':           ('tarjetas_trns', 'fecha_creacion', 'usuario', False),
    'mercadopago':        ('mercadopago_trns', 'fecha_carga', 'usuario', False),
    'rappi':              ('rappi_trns', 'fecha_carga', 'usuario', True),
    'pedidosya':          ('pedidosya_trns', 'fecha_carga', 'usuario', True),
    'gastos':             ('gastos_trns', 'created_at', 'usuario', False),
    'ventas':             ('ventas_trns', 'fecha_carga', 'usuario', False),
    'facturas':           ('facturas_trns', 'created_at', 'usuario', False),
    'cuentas_corrientes': ('cuentas_corrientes_trns', 'created_at', 'usuario', False),
    'anticipos':          ('anticipos_recibidos', 'created_at', 'created_by', False),
    'anticipos_consumo':  ('anticipos_estados_caja', 'timestamp_accion', 'usuario', False),
    'adjuntos':           ('imagenes_adjuntos', 'subido_en', 'subido_por', False),
}
_REGISTRO_INFO_POR_TABLA = {v[0]: k for k, v in REGISTRO_INFO_TABLAS.items()}
_REGISTRO_INFO_CAMPOS_RUIDO = {'ult_mod', 'updated_at', 'update_by', 'updated_by', 'fecha_carga', 'usuario', 'id'}


def _registro_info_puede_ver(clave, row):
    local = row.get('local')
    role = (session.get('role') or '').lower()
    lvl = get_user_level()
    if role in ('reporte_bk', 'gestion_ng'):
        return clave == 'anticipos'
    if lvl in (4, 6):
        es_anticipo = clave == 'anticipos' or (
            clave == 'adjuntos' and str(row.get('entity_type') or '').startswith('anticipo'))
        return es_anticipo and can_user_access_local_for_anticipos(local)
    if lvl >= 3:
        return True
    propios = set(session.get('available_locales') or [])
    if session.get('local'):
        propios.add(session.get('local'))
    return local in propios


def _registro_info_iguales(a, b):
    try:
        return abs(float(a) - float(b)) < 0.005
    except (TypeError, ValueError):
        return str(a if a is not None else '').strip() == str(b if b is not None else '').strip()


@app.get('/api/registro_info')
@login_required
def api_registro_info():
    clave = (request.args.get('tabla') or '').strip()
    clave = _REGISTRO_INFO_POR_TABLA.get(clave, clave)
    conf = REGISTRO_INFO_TABLAS.get(clave)
    raw_id = (request.args.get('id') or '').strip()
    # Las imagenes se identifican en pantalla por su ruta en GCS (gcs_path), no por el id numerico.
    por_ruta = clave == 'adjuntos' and raw_id and not raw_id.isdigit()
    rid = int(raw_id) if raw_id.isdigit() else 0
    if not conf or (rid <= 0 and not por_ruta):
        return jsonify(success=False, msg='Parámetros inválidos'), 400
    tabla, col_alta, col_usuario, alta_se_pisa = conf

    conn = get_db_connection()
    cur = conn.cursor(dictionary=True)
    try:
        if por_ruta:
            cur.execute("SELECT * FROM imagenes_adjuntos WHERE gcs_path = %s ORDER BY id LIMIT 1", (raw_id,))
        else:
            cur.execute(f"SELECT * FROM {tabla} WHERE id = %s", (rid,))
        row = cur.fetchone()
        if not row:
            return jsonify(success=False, msg='No hay datos de carga para este registro'), 404
        rid = row['id']
        if not _registro_info_puede_ver(clave, row):
            return jsonify(success=False, msg='Sin acceso a este registro'), 403

        cur.execute("""
            SELECT fecha_hora, usuario, accion, datos_anteriores, datos_cambios, descripcion
            FROM auditoria
            WHERE registro_id = %s AND tabla = %s
            ORDER BY fecha_hora, id
        """, (rid, tabla))
        logs = cur.fetchall()

        def _json(v):
            if not v:
                return {}
            try:
                return json.loads(v) if isinstance(v, str) else (v or {})
            except Exception:
                return {}

        # El usuario de la fila puede pisarse al editar (ej. ventas_trns) y en rappi/pedidosya la
        # fecha de carga tiene ON UPDATE: el alta real sale del INSERT o del estado previo al 1er cambio.
        cargado_en = row.get(col_alta)
        cargado_por = row.get(col_usuario)
        alta_log = next((l for l in logs if l['accion'] == 'INSERT'), None)
        primer_cambio = next((l for l in logs if l['accion'] != 'INSERT'), None)
        if alta_log:
            cargado_por = alta_log['usuario'] or cargado_por
            if alta_se_pisa:
                cargado_en = alta_log['fecha_hora']
        elif primer_cambio:
            antes = _json(primer_cambio['datos_anteriores'])
            cargado_por = antes.get(col_usuario) or cargado_por
            if alta_se_pisa:
                cargado_en = antes.get(col_alta) or cargado_en

        historial = []
        for l in logs:
            if l['accion'] == 'INSERT':
                continue
            cambios = []
            for campo, v in _json(l['datos_cambios']).items():
                if campo in _REGISTRO_INFO_CAMPOS_RUIDO or not isinstance(v, dict):
                    continue
                if _registro_info_iguales(v.get('anterior'), v.get('nuevo')):
                    continue
                cambios.append({'campo': campo, 'anterior': v.get('anterior'), 'nuevo': v.get('nuevo')})
            if l['accion'] == 'UPDATE' and not cambios:
                continue
            historial.append({
                'fecha_hora': l['fecha_hora'],
                'usuario': l['usuario'],
                'accion': l['accion'],
                'cambios': cambios,
                'descripcion': l['descripcion'] if not cambios else None,
            })

        return jsonify(
            success=True,
            tabla=clave,
            id=rid,
            cargado_en=cargado_en,
            cargado_por=cargado_por,
            historial=historial,
        )
    finally:
        cur.close(); conn.close()


def crear_snapshot_local(conn, local, fecha, usuario):
    """
    Congela (copia) la foto del día por local a tablas *snap*.
    Idempotente: podés borrar e insertar, o usar UPSERT por (local, fecha, ...).
    """
    # --- REMESAS (ejemplo simple) ---
    cur = conn.cursor()
    cur.execute("""
        INSERT INTO remesas_snap (local, fecha, caja, turno, nro_remesa, precinto, monto, retirada, retirada_por, fuente_usuario, ts_snap)
        SELECT local, DATE(fecha) AS fecha, caja, turno, nro_remesa, precinto, monto, retirada, retirada_por, %s, NOW()
        FROM remesas_trns
        WHERE local=%s AND DATE(fecha)=%s
        ON DUPLICATE KEY UPDATE
          monto=VALUES(monto), retirada=VALUES(retirada), retirada_por=VALUES(retirada_por), ts_snap=VALUES(ts_snap)
    """, (usuario, local, fecha))
    cur.close()

    # --- TARJETAS (ejemplo simple) ---
    cur = conn.cursor()
    cur.execute("""
        INSERT INTO tarjetas_snap (local, fecha, caja, turno, tarjeta, terminal, lote, monto, fuente_usuario, ts_snap)
        SELECT local, DATE(fecha), caja, turno, tarjeta, terminal, lote, monto, %s, NOW()
        FROM tarjetas_trns
        WHERE local=%s AND DATE(fecha)=%s
        ON DUPLICATE KEY UPDATE
          monto=VALUES(monto), ts_snap=VALUES(ts_snap)
    """, (usuario, local, fecha))
    cur.close()

    # --- TIPS TARJETAS (opcional) ---
    cur = conn.cursor()
    cur.execute(f"""
        INSERT INTO tips_tarjetas_snap
          (local, fecha, caja, turno, terminal, lote, {", ".join(_ALL_TIP_COLS)}, fuente_usuario, ts_snap)
        SELECT local, DATE(fecha), caja, turno, terminal, lote, {", ".join(_ALL_TIP_COLS)}, %s, NOW()
        FROM tips_tarjetas
        WHERE local=%s AND DATE(fecha)=%s
        ON DUPLICATE KEY UPDATE
          ts_snap=VALUES(ts_snap) {"" if not _ALL_TIP_COLS else ","}
          {", ".join([f"{c}=VALUES({c})" for c in _ALL_TIP_COLS])}
    """, (usuario, local, fecha))
    cur.close()

    # >>> Agregá aquí otras fuentes (MP, Rappi, Gastos, etc.) con el mismo patrón.


# ========================================================================
# ENDPOINT TEMPORAL: Aumentar tamaño de columna 'tab' en imagenes_adjuntos
# 

## ______________________ GESTIÓN DE USUARIOS _______________________

@app.route('/gestion-usuarios')
@login_required
@role_min_required(2)  # Mínimo nivel 2 (encargado)
def gestion_usuarios():
    """
    Página de gestión de usuarios.
    Si el usuario es admin_anticipos (nivel 6), redirigir a gestión de usuarios de anticipos.
    """
    user_level = get_user_level()
    if user_level == 6:
        # Admin de anticipos ve la página específica de gestión de usuarios de anticipos
        return render_template('gestion_usuarios_anticipos.html')
    # Otros niveles ven la página normal
    return render_template('gestion_usuarios.html')


@app.route('/gestion-anticipos')
@login_required
@role_min_required(3)  # Accesible para auditores (nivel 3) y superiores
def gestion_anticipos_page():
    """
    Página de gestión de anticipos recibidos.
    Accesible para:
    - auditores (nivel 3): pueden consumir/desconsumir si local no está auditado
    - anticipos (nivel 4): solo ve y crea anticipos en sus locales asignados
    - admin_anticipos (nivel 6): gestiona todos los anticipos
    """
    return render_template('gestion_anticipos.html')


@app.route('/api/mi_nivel', methods=['GET'])
@login_required
def api_mi_nivel():
    """Devuelve el nivel y local del usuario actual"""
    return jsonify(
        level=get_user_level(),
        local=session.get('local', '')
    )


@app.route('/api/mi_perfil_anticipos', methods=['GET'])
@login_required
def api_mi_perfil_anticipos():
    """
    Devuelve el perfil del usuario actual para anticipos.
    Incluye:
    - level: nivel del usuario
    - allowed_locales: locales a los que tiene acceso ([] significa todos)
    - can_delete: si puede eliminar anticipos
    - can_consume: si puede consumir/desconsumir anticipos
    """
    user_level = get_user_level()
    allowed_locales = get_user_allowed_locales()

    # Solo auditores (nivel 3 y 5) y admin_anticipos (nivel 6+) ven todos los locales
    # Nivel 4 (anticipos) debe conservar sus locales asignados
    if user_level >= 3 and user_level != 4:
        allowed_locales = []  # [] = acceso a todos los locales

    if _anticipos_solo_lectura():
        return jsonify(
            success=True, level=user_level, allowed_locales=[],
            can_delete=False, can_consume=False, has_full_access=False, can_send_oppen=False,
            solo_lectura=True, can_export=_puede_exportar_anticipos(),
        )

    return jsonify(
        success=True,
        level=user_level,
        allowed_locales=allowed_locales,
        can_delete=(user_level >= 4),  # Nivel 4 (anticipos) y superiores pueden eliminar
        can_consume=(user_level >= 3),  # Auditores pueden consumir/desconsumir si local no está auditado
        has_full_access=(user_level >= 6),  # Admin tiene acceso total
        oppen_custcode_opciones=_anticipos_custcode_cfg()[0],
        oppen_custcode_fijo=_anticipos_custcode_cfg()[1],
        oppen_custcode_default=_anticipos_custcode_cfg()[2],
        can_send_oppen=puede_enviar_anticipos_oppen(user_level),
        can_export=_puede_exportar_anticipos(),
    )


def _anticipos_custcode_cfg():
    from modules.oppen_integration import ANTICIPOS_CUSTCODE_OPCIONES, ANTICIPOS_CUSTCODE_FIJO, OppenClient
    return ANTICIPOS_CUSTCODE_OPCIONES, ANTICIPOS_CUSTCODE_FIJO, OppenClient.DEFAULT_CUSTOMER


@app.route('/api/usuarios/listar', methods=['GET'])
@login_required
@role_min_required(2)
def api_usuarios_listar():
    """
    Lista usuarios que el usuario actual puede ver:
    - Nivel 2 (encargado): ve cajeros de su local
    - Nivel 3 (auditor): ve encargados
    - Nivel 4 (jefe_auditor): ve auditores
    """
    user_level = get_user_level()
    user_local = session.get('local')

    conn = get_db_connection()
    cur = conn.cursor(dictionary=True)

    try:
        # Determinar qué roles puede ver según el nivel
        if user_level == 2:
            # Encargado ve cajeros de su local
            cur.execute("""
                SELECT u.id, u.username, r.name as role, u.local, u.society, u.first_login,
                       CASE r.name
                           WHEN 'cajero' THEN 1
                           WHEN 'encargado' THEN 2
                           WHEN 'auditor' THEN 3
                           WHEN 'jefe_auditor' THEN 4
                           ELSE 0
                       END as role_level
                FROM users u
                JOIN roles r ON u.role_id = r.id
                WHERE r.name = 'cajero' AND u.local = %s
                ORDER BY u.username
            """, (user_local,))
        elif user_level == 3:
            # Auditor ve encargados
            cur.execute("""
                SELECT u.id, u.username, r.name as role, u.local, u.society, u.first_login,
                       CASE r.name
                           WHEN 'cajero' THEN 1
                           WHEN 'encargado' THEN 2
                           WHEN 'auditor' THEN 3
                           WHEN 'jefe_auditor' THEN 4
                           ELSE 0
                       END as role_level
                FROM users u
                JOIN roles r ON u.role_id = r.id
                WHERE r.name = 'encargado'
                ORDER BY u.username
            """)
        elif user_level >= 4:
            # Jefe Auditor ve auditores
            cur.execute("""
                SELECT u.id, u.username, r.name as role, u.local, u.society, u.first_login,
                       CASE r.name
                           WHEN 'cajero' THEN 1
                           WHEN 'encargado' THEN 2
                           WHEN 'auditor' THEN 3
                           WHEN 'jefe_auditor' THEN 4
                           ELSE 0
                       END as role_level
                FROM users u
                JOIN roles r ON u.role_id = r.id
                WHERE r.name = 'auditor'
                ORDER BY u.username
            """)
        else:
            cur.close()
            conn.close()
            return jsonify(success=False, msg='Sin permisos'), 403

        users = cur.fetchall() or []
        cur.close()
        conn.close()

        return jsonify(success=True, users=users)

    except Exception as e:
        try:
            cur.close()
        except:
            pass
        try:
            conn.close()
        except:
            pass
        return jsonify(success=False, msg=str(e)), 500


@app.route('/api/usuarios/crear', methods=['POST'])
@login_required
@role_min_required(2)
def api_usuarios_crear():
    """
    Crea un nuevo usuario según los permisos:
    - Nivel 2 crea cajeros
    - Nivel 3 crea encargados
    - Nivel 4 crea auditores
    - Nivel 5 (jefe_auditor) crea admin_anticipos
    """
    data = request.get_json() or {}
    username = data.get('username', '').strip()
    rol = data.get('rol', '').strip()
    local = data.get('local', '').strip()
    locales = data.get('locales') or []  # NUEVO: Lista de locales para múltiples locales

    # Sanitizar locales
    locales = [str(loc).strip() for loc in locales if str(loc).strip()]

    # Validación básica
    if not (username and rol):
        return jsonify(success=False, msg='Faltan datos requeridos'), 400

    user_level = get_user_level()

    # Validar que el usuario puede crear ese rol
    if user_level == 2 and rol != 'cajero':
        return jsonify(success=False, msg='Solo podés crear cajeros'), 403
    elif user_level == 3 and rol != 'encargado':
        return jsonify(success=False, msg='Solo podés crear encargados'), 403
    elif user_level == 4 and rol != 'auditor':
        return jsonify(success=False, msg='Solo podés crear auditores'), 403
    elif user_level >= 5 and rol not in ('auditor', 'admin_anticipos'):
        return jsonify(success=False, msg='Solo podés crear auditores o administradores de anticipos'), 403

    # Si se está creando un auditor o admin_anticipos y no hay local, asignar "OFICINA CENTRAL"
    if rol in ('auditor', 'admin_anticipos') and not local:
        local = 'OFICINA CENTRAL'

    # Para otros roles, el local es obligatorio
    if not local:
        return jsonify(success=False, msg='El local es requerido'), 400

    # Obtener society del local desde la tabla locales
    conn_temp = get_db_connection()
    cur_temp = conn_temp.cursor(dictionary=True)
    try:
        cur_temp.execute("SELECT society FROM locales WHERE local = %s LIMIT 1", (local,))
        local_info = cur_temp.fetchone()
        society = local_info['society'] if local_info and local_info.get('society') else ''
        cur_temp.close()
        conn_temp.close()
    except:
        society = ''
        try:
            cur_temp.close()
        except:
            pass
        try:
            conn_temp.close()
        except:
            pass

    try:
        # Crear usuario con contraseña dummy (será reemplazada en el primer login)
        # El usuario establecerá su propia contraseña la primera vez que se logee
        dummy_password = '__PRIMER_LOGIN_PENDIENTE__'  # Contraseña temporal que nunca se usará
        pages_slugs = ['index', 'resumen_local']  # Páginas por defecto

        # NUEVO: Pasar locales si se proporcionan (para Encargados con múltiples locales)
        result = create_user(username, dummy_password, rol, local, society, pages_slugs, status='active', locales=locales if locales else None)

        # Marcar como primer login pendiente
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("UPDATE users SET first_login=FALSE WHERE id=%s", (result['user_id'],))
        conn.commit()
        cur.close()
        conn.close()

        return jsonify(success=True, user_id=result['user_id'], username=username)

    except ValueError as ve:
        return jsonify(success=False, msg=str(ve)), 400
    except Exception as e:
        return jsonify(success=False, msg=f'Error al crear usuario: {str(e)}'), 500


@app.route('/api/usuarios/eliminar/<user_id>', methods=['DELETE'])
@login_required
@role_min_required(2)
def api_usuarios_eliminar(user_id):
    """
    Elimina un usuario.
    Solo nivel 2+ puede eliminar usuarios de nivel inferior.
    """
    user_level = get_user_level()

    conn = get_db_connection()
    cur = conn.cursor(dictionary=True)

    try:
        # Obtener información del usuario a eliminar
        cur.execute("""
            SELECT u.id, u.username, r.level AS role_level
            FROM users u
            JOIN roles r ON u.role_id = r.id
            WHERE u.id = %s
        """, (user_id,))
        user_to_delete = cur.fetchone()

        if not user_to_delete:
            return jsonify(success=False, msg='Usuario no encontrado'), 404

        target_level = int(user_to_delete['role_level'])

        # Verificar permisos: solo puedo eliminar usuarios de nivel inferior
        if target_level >= user_level:
            return jsonify(success=False, msg='No tenés permisos para eliminar este usuario'), 403

        # No permitir eliminar al usuario actual
        if user_id == session.get('user_id'):
            return jsonify(success=False, msg='No podés eliminarte a vos mismo'), 400

        # Eliminar relaciones en user_pages
        cur.execute("DELETE FROM user_pages WHERE user_id = %s", (user_id,))

        # Eliminar usuario
        cur.execute("DELETE FROM users WHERE id = %s", (user_id,))

        conn.commit()
        cur.close()
        conn.close()

        return jsonify(success=True, msg=f'Usuario "{user_to_delete["username"]}" eliminado correctamente')

    except Exception as e:
        conn.rollback()
        cur.close()
        conn.close()
        return jsonify(success=False, msg=f'Error al eliminar usuario: {str(e)}'), 500


## ______________________ PRIMER LOGIN Y CAMBIO DE CONTRASEÑA _______________________

@app.route('/api/cambiar_password_primer_login', methods=['POST'])
@login_required
def api_cambiar_password_primer_login():
    """
    Permite al usuario cambiar su contraseña en el primer login.
    Solo funciona si el usuario tiene status='pending_first_login'.
    """
    data = request.get_json() or {}
    nueva_password = data.get('nueva_password', '').strip()

    if not nueva_password:
        return jsonify(success=False, msg='La contraseña no puede estar vacía'), 400

    if len(nueva_password) < 6:
        return jsonify(success=False, msg='La contraseña debe tener al menos 6 caracteres'), 400

    user_id = session.get('user_id')
    if not user_id:
        return jsonify(success=False, msg='Sesión inválida'), 401

    conn = get_db_connection()
    cur = conn.cursor(dictionary=True)

    try:
        # Verificar que el usuario esté en primer login (first_login=FALSE)
        cur.execute("SELECT id, first_login FROM users WHERE id=%s", (user_id,))
        user = cur.fetchone()

        if not user:
            cur.close()
            conn.close()
            return jsonify(success=False, msg='Usuario no encontrado'), 404

        if user.get('first_login') == 1 or user.get('first_login') == True:
            cur.close()
            conn.close()
            return jsonify(success=False, msg='Este usuario ya realizó su primer login'), 400

        # Hashear nueva contraseña
        pw_hash = bcrypt.hashpw(nueva_password.encode('utf-8'), bcrypt.gensalt()).decode('utf-8')

        # Actualizar contraseña y marcar first_login como TRUE
        cur.execute("""
            UPDATE users
            SET password=%s, first_login=TRUE
            WHERE id=%s
        """, (pw_hash, user_id))

        conn.commit()
        cur.close()
        conn.close()

        return jsonify(success=True, msg='Contraseña actualizada correctamente')

    except Exception as e:
        try:
            conn.rollback()
        except:
            pass
        try:
            cur.close()
        except:
            pass
        try:
            conn.close()
        except:
            pass
        return jsonify(success=False, msg=str(e)), 500


# ==================================================================================
# ENDPOINTS: Gestión de usuarios de anticipos (solo para admin_anticipos nivel 6)
# ==================================================================================

@app.route('/api/usuarios_anticipos/listar', methods=['GET'])
@login_required
@role_min_required(6)  # Solo admin_anticipos
def api_usuarios_anticipos_listar():
    """
    Lista todos los usuarios con rol 'anticipos' (nivel 4) con sus locales asignados.
    Solo accesible para admin_anticipos (nivel 6).
    """
    try:
        conn = get_db_connection()
        cur = conn.cursor(dictionary=True)

        # Obtener usuarios con rol anticipos (nivel 4)
        cur.execute("""
            SELECT
                u.id,
                u.username,
                u.status,
                u.created_at,
                r.name as role_name,
                r.level as role_level
            FROM users u
            INNER JOIN roles r ON r.id = u.role_id
            WHERE r.level = 4
            ORDER BY u.username ASC
        """)
        usuarios = cur.fetchall()

        # Para cada usuario, obtener sus locales asignados
        for usuario in usuarios:
            cur.execute("""
                SELECT local
                FROM user_local_permissions
                WHERE username = %s
                ORDER BY local ASC
            """, (usuario['username'],))
            locales_rows = cur.fetchall()
            usuario['locales_asignados'] = [row['local'] for row in locales_rows]

        cur.close()
        conn.close()

        return jsonify(success=True, usuarios=usuarios)

    except Exception as e:
        print(f"❌ ERROR api_usuarios_anticipos_listar: {e}")
        import traceback
        traceback.print_exc()
        return jsonify(success=False, msg=str(e)), 500


@app.route('/api/usuarios_anticipos/crear', methods=['POST'])
@login_required
@role_min_required(6)  # Solo admin_anticipos
def api_usuarios_anticipos_crear():
    """
    Crea un nuevo usuario con rol 'anticipos' (nivel 4).
    Body: {
        "username": "juan.anticipos",
        "locales": ["Ribs Infanta", "La Mala"]  // Opcional
    }
    """
    try:
        data = request.get_json() or {}
        username = (data.get('username') or '').strip()
        locales = data.get('locales') or []

        if not username:
            return jsonify(success=False, msg='Username requerido'), 400

        if len(username) < 3:
            return jsonify(success=False, msg='Username debe tener al menos 3 caracteres'), 400

        conn = get_db_connection()
        cur = conn.cursor(dictionary=True)

        # Verificar que el usuario no exista
        cur.execute("SELECT id FROM users WHERE username = %s", (username,))
        if cur.fetchone():
            cur.close()
            conn.close()
            return jsonify(success=False, msg=f'El usuario {username} ya existe'), 400

        # Obtener el role_id del rol 'anticipos' (nivel 4)
        cur.execute("SELECT id FROM roles WHERE level = 4 LIMIT 1")
        role_row = cur.fetchone()
        if not role_row:
            cur.close()
            conn.close()
            return jsonify(success=False, msg='Rol anticipos no encontrado. Ejecutá la migración de roles.'), 500

        role_id = role_row['id']

        # Generar UUID para el usuario
        user_id = str(uuid.uuid4())

        # Crear el usuario
        # Password vacío + first_login=0 = cualquier contraseña en el primer login será válida
        # Los campos local y society se dejan vacíos porque los anticipos se manejan por user_local_permissions
        cur.execute("""
            INSERT INTO users (id, username, password, role_id, local, society, status, first_login, created_at)
            VALUES (%s, %s, '', %s, '', '', 'active', 0, NOW())
        """, (user_id, username, role_id))

        # Nota: No usar lastrowid porque estamos usando UUID, no AUTO_INCREMENT

        # Asignar locales si se especificaron
        admin_username = session.get('username', 'sistema')
        for local in locales:
            local = local.strip()
            if local:
                try:
                    cur.execute("""
                        INSERT INTO user_local_permissions (username, local, created_by, created_at)
                        VALUES (%s, %s, %s, NOW())
                    """, (username, local, admin_username))
                except Exception as e:
                    print(f"⚠️  Warning: No se pudo asignar local {local}: {e}")

        conn.commit()

        # Registrar en auditoría
        from modules.tabla_auditoria import registrar_auditoria
        registrar_auditoria(
            conn=conn,
            accion='INSERT',
            tabla='users',
            registro_id=username,  # Usar username en lugar de UUID para compatibilidad
            datos_nuevos={
                'id': user_id,
                'username': username,
                'role': 'anticipos',
                'locales_asignados': locales
            },
            descripcion=f"Usuario anticipos creado: {username}"
        )

        cur.close()
        conn.close()

        return jsonify(success=True, msg=f'Usuario {username} creado correctamente', user_id=user_id)

    except Exception as e:
        print(f"❌ ERROR api_usuarios_anticipos_crear: {e}")
        import traceback
        traceback.print_exc()
        return jsonify(success=False, msg=str(e)), 500


@app.route('/api/usuarios_anticipos/<username>/locales/asignar', methods=['POST'])
@login_required
@role_min_required(6)  # Solo admin_anticipos
def api_usuarios_anticipos_asignar_local(username):
    """
    Asigna un local a un usuario de anticipos.
    Body: { "local": "Ribs Infanta" }
    """
    try:
        data = request.get_json() or {}
        local = (data.get('local') or '').strip()

        if not local:
            return jsonify(success=False, msg='Local requerido'), 400

        conn = get_db_connection()
        cur = conn.cursor(dictionary=True)

        # Verificar que el usuario existe y es de anticipos
        cur.execute("""
            SELECT u.id, r.level
            FROM users u
            INNER JOIN roles r ON r.id = u.role_id
            WHERE u.username = %s
        """, (username,))
        user = cur.fetchone()

        if not user:
            cur.close()
            conn.close()
            return jsonify(success=False, msg=f'Usuario {username} no encontrado'), 404

        if user['level'] != 4:
            cur.close()
            conn.close()
            return jsonify(success=False, msg=f'El usuario {username} no es de tipo anticipos'), 400

        # Verificar si ya tiene el local asignado
        cur.execute("""
            SELECT id FROM user_local_permissions
            WHERE username = %s AND local = %s
        """, (username, local))

        if cur.fetchone():
            cur.close()
            conn.close()
            return jsonify(success=False, msg=f'El local {local} ya está asignado a {username}'), 400

        # Asignar el local
        admin_username = session.get('username', 'sistema')
        cur.execute("""
            INSERT INTO user_local_permissions (username, local, created_by, created_at)
            VALUES (%s, %s, %s, NOW())
        """, (username, local, admin_username))

        conn.commit()

        # Registrar en auditoría
        from modules.tabla_auditoria import registrar_auditoria
        registrar_auditoria(
            conn=conn,
            accion='INSERT',
            tabla='user_local_permissions',
            registro_id=cur.lastrowid,
            datos_nuevos={
                'username': username,
                'local': local,
                'created_by': admin_username
            },
            descripcion=f"Local {local} asignado a {username}"
        )

        cur.close()
        conn.close()

        return jsonify(success=True, msg=f'Local {local} asignado correctamente a {username}')

    except Exception as e:
        print(f"❌ ERROR api_usuarios_anticipos_asignar_local: {e}")
        import traceback
        traceback.print_exc()
        return jsonify(success=False, msg=str(e)), 500


@app.route('/api/usuarios_anticipos/<username>/locales/<local>/quitar', methods=['DELETE'])
@login_required
@role_min_required(6)  # Solo admin_anticipos
def api_usuarios_anticipos_quitar_local(username, local):
    """
    Quita un local asignado a un usuario de anticipos.
    """
    try:
        from urllib.parse import unquote
        local = unquote(local)  # Decodificar URL encoding

        conn = get_db_connection()
        cur = conn.cursor(dictionary=True)

        # Verificar que el usuario existe y es de anticipos
        cur.execute("""
            SELECT u.id, r.level
            FROM users u
            INNER JOIN roles r ON r.id = u.role_id
            WHERE u.username = %s
        """, (username,))
        user = cur.fetchone()

        if not user:
            cur.close()
            conn.close()
            return jsonify(success=False, msg=f'Usuario {username} no encontrado'), 404

        if user['level'] != 4:
            cur.close()
            conn.close()
            return jsonify(success=False, msg=f'El usuario {username} no es de tipo anticipos'), 400

        # Eliminar el permiso
        cur.execute("""
            DELETE FROM user_local_permissions
            WHERE username = %s AND local = %s
        """, (username, local))

        rows_affected = cur.rowcount
        conn.commit()

        # Registrar en auditoría
        from modules.tabla_auditoria import registrar_auditoria
        registrar_auditoria(
            conn=conn,
            accion='DELETE',
            tabla='user_local_permissions',
            registro_id=0,
            datos_anteriores={
                'username': username,
                'local': local
            },
            descripcion=f"Local {local} removido de {username}"
        )

        cur.close()
        conn.close()

        if rows_affected == 0:
            return jsonify(success=False, msg=f'El local {local} no estaba asignado a {username}'), 404

        return jsonify(success=True, msg=f'Local {local} removido correctamente de {username}')

    except Exception as e:
        print(f"❌ ERROR api_usuarios_anticipos_quitar_local: {e}")
        import traceback
        traceback.print_exc()
        return jsonify(success=False, msg=str(e)), 500


@app.route('/api/usuarios_anticipos/resetear_password', methods=['POST'])
@login_required
@role_min_required(6)  # Solo admin_anticipos
def api_usuarios_anticipos_resetear_password():
    """
    Resetea la contraseña de un usuario de anticipos.
    El usuario podrá usar cualquier contraseña en el próximo login.
    Body: { "username": "juan.anticipos" }
    """
    try:
        data = request.get_json() or {}
        username = (data.get('username') or '').strip()

        if not username:
            return jsonify(success=False, msg='Username requerido'), 400

        conn = get_db_connection()
        cur = conn.cursor(dictionary=True)

        # Verificar que el usuario existe y es de anticipos
        cur.execute("""
            SELECT u.id, r.level
            FROM users u
            INNER JOIN roles r ON r.id = u.role_id
            WHERE u.username = %s
        """, (username,))
        user = cur.fetchone()

        if not user:
            cur.close()
            conn.close()
            return jsonify(success=False, msg=f'Usuario {username} no encontrado'), 404

        if user['level'] != 4:
            cur.close()
            conn.close()
            return jsonify(success=False, msg=f'El usuario {username} no es de tipo anticipos'), 400

        # Resetear password (vacío) y first_login=0
        cur.execute("""
            UPDATE users
            SET password = '', first_login = 0
            WHERE username = %s
        """, (username,))

        conn.commit()

        # Registrar en auditoría
        from modules.tabla_auditoria import registrar_auditoria
        registrar_auditoria(
            conn=conn,
            accion='UPDATE',
            tabla='users',
            registro_id=user['id'],
            datos_nuevos={
                'password_reset': True,
                'first_login': 0
            },
            descripcion=f"Contraseña reseteada para {username}"
        )

        cur.close()
        conn.close()

        return jsonify(success=True, msg=f'Contraseña reseteada para {username}')

    except Exception as e:
        print(f"❌ ERROR api_usuarios_anticipos_resetear_password: {e}")
        import traceback
        traceback.print_exc()
        return jsonify(success=False, msg=str(e)), 500


## ====== ANTICIPOS PARA AUDITORES (SOLO VISUALIZACIÓN) ======

@app.route('/anticipos-auditor')
@login_required
@role_min_required(3)  # Solo auditores (nivel 3+)
def anticipos_auditor_page():
    """
    Página de visualización de anticipos para auditores (solo lectura).
    Los auditores pueden ver todos los anticipos con filtros y detalles.
    """
    return render_template('anticipos_auditor.html')


@app.route('/api/anticipos_auditor/listar', methods=['GET'])
@login_required
@role_min_required(3)  # Solo auditores (nivel 3+)
def listar_anticipos_auditor():
    """
    Listar TODOS los anticipos recibidos para auditores (solo lectura).
    Los auditores pueden ver todos los anticipos sin restricción de locales.

    Params:
    - estado: (opcional) 'pendiente', 'consumido', 'eliminado_global'
    - local: (opcional) filtrar por local
    - fecha_desde, fecha_hasta: (opcional) filtrar por fecha_evento
    """
    estado = request.args.get('estado', '').strip()
    local = request.args.get('local', '').strip()
    fecha_desde = request.args.get('fecha_desde', '').strip()
    fecha_hasta = request.args.get('fecha_hasta', '').strip()

    try:
        conn = get_db_connection()
        cur = conn.cursor(dictionary=True)

        # Query similar al de listar_anticipos_recibidos pero sin restricción de permisos
        sql = """
            SELECT
                ar.id, ar.fecha_pago, ar.fecha_evento, ar.importe, ar.divisa,
                ar.tipo_cambio_fecha, ar.cotizacion_divisa, ar.cliente,
                ar.numero_transaccion,
                COALESCE(ma.nombre, ar.medio_pago, '-') AS medio_pago,
                ar.observaciones, ar.local,
                ar.estado as estado_global,
                ar.created_by, ar.created_at, ar.updated_by, ar.updated_at,
                ar.deleted_by, ar.deleted_at,
                -- Verificar si fue consumido realmente
                (SELECT COUNT(*) FROM anticipos_estados_caja aec
                 WHERE aec.anticipo_id = ar.id AND aec.estado = 'consumido') as fue_consumido,
                -- Verificar si tiene adjunto
                CASE WHEN EXISTS (
                    SELECT 1 FROM imagenes_adjuntos ia
                    WHERE ia.entity_type = 'anticipo_recibido'
                      AND ia.entity_id = ar.id
                      AND ia.estado = 'active'
                ) THEN 1 ELSE 0 END as tiene_adjunto
            FROM anticipos_recibidos ar
            LEFT JOIN medios_anticipos ma ON ar.medio_pago_id = ma.id
            WHERE 1=1
        """
        params = []

        # Filtro por estado
        if estado:
            if estado == 'pendiente':
                sql += """ AND ar.estado = 'pendiente'
                          AND (SELECT COUNT(*) FROM anticipos_estados_caja aec
                               WHERE aec.anticipo_id = ar.id AND aec.estado = 'consumido') = 0 """
            elif estado == 'consumido':
                sql += """ AND (SELECT COUNT(*) FROM anticipos_estados_caja aec
                               WHERE aec.anticipo_id = ar.id AND aec.estado = 'consumido') > 0 """
            elif estado == 'eliminado_global':
                sql += " AND ar.estado = 'eliminado_global' "

        # Filtro por local
        if local:
            sql += " AND ar.local = %s "
            params.append(local)

        # Filtros por fecha_evento
        if fecha_desde:
            sql += " AND ar.fecha_evento >= %s "
            params.append(fecha_desde)

        if fecha_hasta:
            sql += " AND ar.fecha_evento <= %s "
            params.append(fecha_hasta)

        sql += " ORDER BY ar.fecha_evento DESC, ar.created_at DESC "

        cur.execute(sql, params)
        rows = cur.fetchall()

        # Procesar cada anticipo para convertir tipos
        anticipos = []
        for anticipo in rows:
            # Convertir Decimal a float
            if anticipo.get('importe') is not None:
                anticipo['importe'] = float(anticipo['importe'])
            if anticipo.get('tipo_cambio_fecha') is not None and isinstance(anticipo['tipo_cambio_fecha'], (int, float)):
                anticipo['tipo_cambio_fecha'] = float(anticipo['tipo_cambio_fecha'])

            # Convertir fechas a string
            if anticipo.get('fecha_pago'):
                if hasattr(anticipo['fecha_pago'], 'strftime'):
                    anticipo['fecha_pago'] = anticipo['fecha_pago'].strftime('%Y-%m-%d')
                else:
                    anticipo['fecha_pago'] = str(anticipo['fecha_pago'])

            if anticipo.get('fecha_evento'):
                if hasattr(anticipo['fecha_evento'], 'strftime'):
                    anticipo['fecha_evento'] = anticipo['fecha_evento'].strftime('%Y-%m-%d')
                else:
                    anticipo['fecha_evento'] = str(anticipo['fecha_evento'])

            # Convertir timestamps a ISO string
            for campo in ['created_at', 'updated_at', 'deleted_at']:
                if anticipo.get(campo):
                    if hasattr(anticipo[campo], 'isoformat'):
                        anticipo[campo] = anticipo[campo].isoformat()
                    else:
                        anticipo[campo] = str(anticipo[campo])

            # Si fue consumido en alguna caja, el estado debe ser 'consumido'
            if anticipo['fue_consumido'] > 0:
                anticipo['estado'] = 'consumido'
            else:
                anticipo['estado'] = anticipo['estado_global']

            # Eliminar campos auxiliares
            del anticipo['estado_global']
            del anticipo['fue_consumido']

            anticipos.append(anticipo)

        cur.close()
        conn.close()

        return jsonify(success=True, anticipos=anticipos)

    except Exception as e:
        print("❌ ERROR listar_anticipos_auditor:", e)
        import traceback
        traceback.print_exc()
        return jsonify(success=False, msg=str(e)), 500


## ====== MEDIOS DE PAGO PARA ANTICIPOS ======

@app.route('/api/medios_anticipos/listar', methods=['GET'])
@login_required
@role_min_required(6)  # Solo admin_anticipos
def api_medios_anticipos_listar():
    """
    Listar todos los medios de pago para anticipos.
    Solo para admin_anticipos (level 6+)
    """
    try:
        conn = get_db_connection()
        cur = conn.cursor(dictionary=True)

        from modules.oppen_integration import _ensure_anticipos_oppen_columns
        _ensure_anticipos_oppen_columns(conn)
        cur.execute("""
            SELECT
                id,
                nombre,
                activo,
                es_efectivo,
                paymode_oppen,
                created_at,
                updated_at
            FROM medios_anticipos
            ORDER BY
                CASE nombre
                    WHEN 'Efectivo' THEN 1
                    ELSE 2
                END,
                nombre ASC
        """)

        medios = cur.fetchall()

        # Convertir timestamps a string
        for medio in medios:
            if medio.get('created_at'):
                medio['created_at'] = medio['created_at'].isoformat() if hasattr(medio['created_at'], 'isoformat') else str(medio['created_at'])
            if medio.get('updated_at'):
                medio['updated_at'] = medio['updated_at'].isoformat() if hasattr(medio['updated_at'], 'isoformat') else str(medio['updated_at'])

        cur.close()
        conn.close()

        return jsonify(success=True, medios=medios)

    except Exception as e:
        print("❌ ERROR api_medios_anticipos_listar:", e)
        import traceback
        traceback.print_exc()
        return jsonify(success=False, msg=str(e)), 500


@app.route('/api/medios_anticipos/crear', methods=['POST'])
@login_required
@role_min_required(6)  # Solo admin_anticipos
def api_medios_anticipos_crear():
    """
    Crear un nuevo medio de pago para anticipos.
    Solo para admin_anticipos (level 6+)

    Body JSON:
    {
        "nombre": "Nombre del medio",
        "es_efectivo": 0/1
    }
    """
    try:
        data = request.get_json()
        nombre = data.get('nombre', '').strip()
        es_efectivo = int(data.get('es_efectivo', 0))

        if not nombre:
            return jsonify(success=False, msg='El nombre es obligatorio'), 400

        conn = get_db_connection()
        cur = conn.cursor()

        # Verificar si ya existe
        cur.execute("SELECT id FROM medios_anticipos WHERE nombre = %s", (nombre,))
        if cur.fetchone():
            cur.close()
            conn.close()
            return jsonify(success=False, msg=f'Ya existe un medio de pago con el nombre "{nombre}"'), 400

        # Insertar
        cur.execute("""
            INSERT INTO medios_anticipos (nombre, es_efectivo, activo)
            VALUES (%s, %s, 1)
        """, (nombre, es_efectivo))

        conn.commit()
        nuevo_id = cur.lastrowid

        cur.close()
        conn.close()

        print(f"✅ Medio de pago creado: ID={nuevo_id}, nombre={nombre}, es_efectivo={es_efectivo}")

        return jsonify(success=True, msg='Medio de pago creado correctamente', id=nuevo_id)

    except Exception as e:
        print("❌ ERROR api_medios_anticipos_crear:", e)
        import traceback
        traceback.print_exc()
        return jsonify(success=False, msg=str(e)), 500


@app.route('/api/medios_anticipos/<int:medio_id>', methods=['DELETE'])
@login_required
@role_min_required(6)  # Solo admin_anticipos
def api_medios_anticipos_eliminar(medio_id):
    """
    Eliminar (desactivar) un medio de pago.
    Solo para admin_anticipos (level 6+)

    IMPORTANTE: No se elimina físicamente, solo se desactiva (activo=0)
    para no romper referencias en anticipos existentes.
    """
    try:
        conn = get_db_connection()
        cur = conn.cursor(dictionary=True)

        # Verificar que existe
        cur.execute("SELECT nombre, es_efectivo FROM medios_anticipos WHERE id = %s", (medio_id,))
        medio = cur.fetchone()

        if not medio:
            cur.close()
            conn.close()
            return jsonify(success=False, msg='Medio de pago no encontrado'), 404

        # No permitir eliminar "Efectivo"
        if medio['nombre'] == 'Efectivo':
            cur.close()
            conn.close()
            return jsonify(success=False, msg='No se puede eliminar el medio "Efectivo" (es el medio por defecto)'), 400

        # Verificar si hay anticipos usando este medio
        cur.execute("SELECT COUNT(*) as count FROM anticipos_recibidos WHERE medio_pago_id = %s", (medio_id,))
        result = cur.fetchone()
        anticipos_count = result['count'] if result else 0

        # Desactivar (no eliminar físicamente)
        cur.execute("UPDATE medios_anticipos SET activo = 0 WHERE id = %s", (medio_id,))
        conn.commit()

        cur.close()
        conn.close()

        msg = f'Medio de pago "{medio["nombre"]}" desactivado correctamente'
        if anticipos_count > 0:
            msg += f' (había {anticipos_count} anticipo(s) usando este medio)'

        print(f"✅ {msg}")

        return jsonify(success=True, msg=msg)

    except Exception as e:
        print("❌ ERROR api_medios_anticipos_eliminar:", e)
        import traceback
        traceback.print_exc()
        return jsonify(success=False, msg=str(e)), 500


@app.route('/api/medios_anticipos/activos', methods=['GET'])
@login_required
def api_medios_anticipos_activos():
    """
    Listar solo medios de pago activos (para uso en formularios).
    Accesible para cualquier usuario autenticado.
    """
    try:
        conn = get_db_connection()
        cur = conn.cursor(dictionary=True)

        from modules.oppen_integration import _ensure_anticipos_oppen_columns
        _ensure_anticipos_oppen_columns(conn)
        cur.execute("""
            SELECT
                id,
                nombre,
                es_efectivo,
                paymode_oppen
            FROM medios_anticipos
            WHERE activo = 1
            ORDER BY
                CASE nombre
                    WHEN 'Efectivo' THEN 1
                    ELSE 2
                END,
                nombre ASC
        """)

        medios = cur.fetchall()

        cur.close()
        conn.close()

        return jsonify(success=True, medios=medios)

    except Exception as e:
        print("❌ ERROR api_medios_anticipos_activos:", e)
        import traceback
        traceback.print_exc()
        return jsonify(success=False, msg=str(e)), 500


## ====== REMESAS NO RETIRADAS - GESTIÓN CENTRALIZADA ======

@app.route('/remesas-no-retiradas')
@login_required
@role_min_required(2)  # Encargados (nivel 2+) y auditores (nivel 3+)
def remesas_no_retiradas_page():
    """
    Página de gestión de remesas no retiradas.
    - Encargados: ven solo su local, pueden marcar como retiradas
    - Auditores: ven todos los locales, pueden editar
    """
    return render_template('remesas_no_retiradas.html')


@app.route('/api/remesas-no-retiradas/listar', methods=['GET'])
@login_required
@role_min_required(2)
def listar_remesas_no_retiradas():
    """
    Lista remesas no retiradas.
    - Encargados: solo ven su local
    - Auditores: ven todos los locales (con filtro opcional)

    Query params:
    - local (opcional): filtrar por local
    - fecha_desde (opcional): filtrar desde fecha
    - fecha_hasta (opcional): filtrar hasta fecha
    """
    try:
        conn = get_db_connection()
        cur = conn.cursor(dictionary=True)

        # Obtener nivel del usuario
        user_id = session.get('user_id')
        cur.execute("SELECT role_id FROM users WHERE id = %s", (user_id,))
        user_row = cur.fetchone()
        if not user_row:
            cur.close()
            conn.close()
            return jsonify(success=False, msg="Usuario no encontrado"), 404

        cur.execute("SELECT level FROM roles WHERE id = %s", (user_row['role_id'],))
        role_row = cur.fetchone()
        user_level = role_row['level'] if role_row else 0

        # Construir query base
        # Filtrar SOLO las NO retiradas: excluir explícitamente valores "retirados"
        query = """
            SELECT
                id,
                local,
                caja,
                turno,
                fecha,
                nro_remesa,
                precinto,
                monto,
                retirada,
                retirada_por,
                fecha_retirada,
                usuario,
                ult_mod
            FROM remesas_trns
            WHERE retirada NOT IN (1, 'Si', 'Sí', 'sí', 'si', 'SI', 'SÍ')
              AND (retirada = 0 OR retirada = 'No' OR retirada IS NULL OR retirada = '')
              AND (estado_contable IS NULL OR estado_contable != 'Archivada')
        """
        params = []

        # Filtros según nivel
        if user_level < 3:
            # Encargado: todos sus locales asignados
            available_locales = session.get('available_locales', [])
            if available_locales:
                placeholders = ','.join(['%s'] * len(available_locales))
                query += f" AND local IN ({placeholders})"
                params.extend(available_locales)
        else:
            # Auditor: puede filtrar por local o ver todos
            local_filtro = request.args.get('local', '').strip()
            if local_filtro:
                query += " AND local = %s"
                params.append(local_filtro)

        # Filtros de fecha
        fecha_desde = request.args.get('fecha_desde', '').strip()
        if fecha_desde:
            query += " AND DATE(fecha) >= %s"
            params.append(fecha_desde)

        fecha_hasta = request.args.get('fecha_hasta', '').strip()
        if fecha_hasta:
            query += " AND DATE(fecha) <= %s"
            params.append(fecha_hasta)

        query += " ORDER BY fecha DESC, id DESC"

        cur.execute(query, params)
        rows = cur.fetchall()

        remesas = []
        for row in rows:
            remesa = dict(row)

            # Convertir tipos
            if remesa.get('monto'):
                remesa['monto'] = float(remesa['monto'])

            if remesa.get('fecha'):
                if hasattr(remesa['fecha'], 'strftime'):
                    remesa['fecha'] = remesa['fecha'].strftime('%Y-%m-%d')
                else:
                    remesa['fecha'] = str(remesa['fecha'])

            if remesa.get('fecha_retirada'):
                if hasattr(remesa['fecha_retirada'], 'strftime'):
                    remesa['fecha_retirada'] = remesa['fecha_retirada'].strftime('%Y-%m-%d')
                elif remesa['fecha_retirada']:
                    remesa['fecha_retirada'] = str(remesa['fecha_retirada'])

            if remesa.get('ult_mod'):
                if hasattr(remesa['ult_mod'], 'isoformat'):
                    remesa['ult_mod'] = remesa['ult_mod'].isoformat()
                else:
                    remesa['ult_mod'] = str(remesa['ult_mod'])

            remesas.append(remesa)

        cur.close()
        conn.close()

        return jsonify(success=True, remesas=remesas, user_level=user_level)

    except Exception as e:
        print("❌ ERROR listar_remesas_no_retiradas:", e)
        import traceback
        traceback.print_exc()
        return jsonify(success=False, msg=str(e)), 500


@app.route('/api/remesas-no-retiradas/<int:remesa_id>/marcar-retirada', methods=['POST'])
@login_required
@role_min_required(2)
def marcar_remesa_retirada(remesa_id):
    """
    Marca una remesa como retirada.
    - Requiere: fecha_retirada, retirada_por
    - Registra en auditoría
    """
    try:
        data = request.get_json() or {}
        fecha_retirada = data.get('fecha_retirada', '').strip()
        retirada_por = data.get('retirada_por', '').strip()

        if not fecha_retirada:
            return jsonify(success=False, msg="La fecha de retiro es requerida"), 400

        if not retirada_por:
            return jsonify(success=False, msg="El nombre de quien retira es requerido"), 400

        conn = get_db_connection()
        cur = conn.cursor(dictionary=True)

        # Obtener remesa actual para auditoría
        cur.execute("""
            SELECT id, local, caja, fecha, turno, monto, retirada, retirada_por, fecha_retirada, estado_contable
            FROM remesas_trns
            WHERE id = %s
        """, (remesa_id,))
        remesa = cur.fetchone()

        if not remesa:
            cur.close()
            conn.close()
            return jsonify(success=False, msg="Remesa no encontrada"), 404

        # VALIDACIÓN DE SEGURIDAD 1: Verificar que no esté ya retirada
        retirada_val = str(remesa['retirada']).strip() if remesa['retirada'] is not None else ''
        if retirada_val.lower() in ('1', 'si', 'sí', 'true') or remesa['retirada'] in (1, True):
            cur.close()
            conn.close()
            return jsonify(success=False, msg="Esta remesa ya está marcada como retirada"), 400

        # VALIDACIÓN DE SEGURIDAD 2: Solo permitir si está en estado Local
        estado_actual = str(remesa.get('estado_contable', '')).strip().upper()
        if estado_actual not in ('', 'LOCAL', 'NONE'):
            cur.close()
            conn.close()
            return jsonify(success=False, msg=f"No se puede marcar como retirada una remesa en estado {estado_actual}"), 400

        # VALIDACIÓN DE SEGURIDAD 3: Verificar permisos (encargados solo su local)
        user_level = session.get('role_level', 0)
        if user_level < 3:  # Encargado
            user_local = session.get('local')
            if remesa['local'] != user_local:
                cur.close()
                conn.close()
                return jsonify(success=False, msg="No tenés permisos para modificar remesas de otro local"), 403

        # Guardar datos anteriores para auditoría
        datos_anteriores = {
            'retirada': str(remesa['retirada']),
            'retirada_por': remesa['retirada_por'],
            'fecha_retirada': remesa['fecha_retirada'].strftime('%Y-%m-%d') if remesa['fecha_retirada'] and hasattr(remesa['fecha_retirada'], 'strftime') else str(remesa['fecha_retirada']) if remesa['fecha_retirada'] else None,
            'estado_contable': 'Local'
        }

        # Actualizar remesa: marcar como retirada y cambiar estado a TRAN
        cur.execute("""
            UPDATE remesas_trns
            SET retirada = 1,
                retirada_por = %s,
                fecha_retirada = %s,
                fecha_marca_retirada = NOW(),
                estado_contable = 'TRAN',
                ult_mod = NOW()
            WHERE id = %s
        """, (retirada_por, fecha_retirada, remesa_id))

        conn.commit()

        # Datos nuevos para auditoría
        datos_nuevos = {
            'retirada': 1,
            'retirada_por': retirada_por,
            'fecha_retirada': fecha_retirada
        }

        # Registrar en auditoría
        registrar_auditoria(
            conn=conn,
            accion='UPDATE',
            tabla='remesas_trns',
            registro_id=remesa_id,
            datos_anteriores=datos_anteriores,
            datos_nuevos=datos_nuevos,
            descripcion=f"Remesa marcada como retirada - Local: {remesa['local']}, Fecha caja: {remesa['fecha']}, Monto: ${remesa['monto']}"
        )

        cur.close()
        conn.close()

        return jsonify(success=True, msg=f"Remesa marcada como retirada correctamente")

    except Exception as e:
        print("❌ ERROR marcar_remesa_retirada:", e)
        import traceback
        traceback.print_exc()
        return jsonify(success=False, msg=str(e)), 500


@app.route('/api/remesas-no-retiradas/<int:remesa_id>/editar', methods=['PUT'])
@login_required
@role_min_required(3)  # Solo auditores
def editar_remesa_retirada(remesa_id):
    """
    Edita fecha_retirada o retirada_por de una remesa.
    Solo para auditores (correcciones).
    - Registra en auditoría
    """
    try:
        data = request.get_json() or {}
        fecha_retirada = data.get('fecha_retirada', '').strip()
        retirada_por = data.get('retirada_por', '').strip()

        if not fecha_retirada and not retirada_por:
            return jsonify(success=False, msg="Debés proporcionar al menos un campo a editar"), 400

        conn = get_db_connection()
        cur = conn.cursor(dictionary=True)

        # Obtener remesa actual
        cur.execute("""
            SELECT id, local, caja, fecha, turno, monto, retirada, retirada_por, fecha_retirada, estado_contable
            FROM remesas_trns
            WHERE id = %s
        """, (remesa_id,))
        remesa = cur.fetchone()

        if not remesa:
            cur.close()
            conn.close()
            return jsonify(success=False, msg="Remesa no encontrada"), 404

        # VALIDACIÓN DE SEGURIDAD: Solo auditores pueden editar, pero no remesas contabilizadas
        estado_actual = str(remesa.get('estado_contable', '')).strip().upper()
        if estado_actual == 'CONTABILIZADA':
            cur.close()
            conn.close()
            return jsonify(success=False, msg="No se puede editar una remesa ya contabilizada. Contactá a un administrador."), 403

        # Guardar datos anteriores
        datos_anteriores = {
            'retirada': str(remesa['retirada']),
            'retirada_por': remesa['retirada_por'],
            'fecha_retirada': remesa['fecha_retirada'].strftime('%Y-%m-%d') if remesa['fecha_retirada'] and hasattr(remesa['fecha_retirada'], 'strftime') else str(remesa['fecha_retirada']) if remesa['fecha_retirada'] else None
        }

        # Construir UPDATE dinámico
        updates = []
        params = []

        if fecha_retirada:
            updates.append("fecha_retirada = %s")
            params.append(fecha_retirada)

        if retirada_por:
            updates.append("retirada_por = %s")
            params.append(retirada_por)

        updates.append("ult_mod = NOW()")
        params.append(remesa_id)

        query = f"UPDATE remesas_trns SET {', '.join(updates)} WHERE id = %s"
        cur.execute(query, params)
        conn.commit()

        # Datos nuevos
        datos_nuevos = {
            'retirada': str(remesa['retirada']),
            'retirada_por': retirada_por if retirada_por else remesa['retirada_por'],
            'fecha_retirada': fecha_retirada if fecha_retirada else datos_anteriores['fecha_retirada']
        }

        # Registrar en auditoría
        registrar_auditoria(
            conn=conn,
            accion='UPDATE',
            tabla='remesas_trns',
            registro_id=remesa_id,
            datos_anteriores=datos_anteriores,
            datos_nuevos=datos_nuevos,
            descripcion=f"Auditor editó datos de retiro - Local: {remesa['local']}, Fecha caja: {remesa['fecha']}"
        )

        cur.close()
        conn.close()

        return jsonify(success=True, msg="Datos de retiro actualizados correctamente")

    except Exception as e:
        print("❌ ERROR editar_remesa_retirada:", e)
        import traceback
        traceback.print_exc()
        return jsonify(success=False, msg=str(e)), 500


@app.route('/api/remesas-no-retiradas/contador', methods=['GET'])
@login_required
@role_min_required(2)
def contador_remesas_no_retiradas():
    """
    Devuelve el contador de remesas no retiradas.
    - Encargados: solo su local
    - Auditores: todos los locales (con filtro opcional)
    """
    try:
        conn = get_db_connection()
        cur = conn.cursor(dictionary=True)

        # Obtener nivel del usuario
        user_id = session.get('user_id')
        cur.execute("SELECT role_id FROM users WHERE id = %s", (user_id,))
        user_row = cur.fetchone()
        if not user_row:
            cur.close()
            conn.close()
            return jsonify(success=False, msg="Usuario no encontrado"), 404

        cur.execute("SELECT level FROM roles WHERE id = %s", (user_row['role_id'],))
        role_row = cur.fetchone()
        user_level = role_row['level'] if role_row else 0

        # Query según nivel
        if user_level < 3:
            # Encargado: todos sus locales asignados
            available_locales = session.get('available_locales', [])
            if available_locales:
                placeholders = ','.join(['%s'] * len(available_locales))
                cur.execute(f"""
                    SELECT COUNT(*) as total
                    FROM remesas_trns
                    WHERE retirada NOT IN (1, 'Si', 'Sí', 'sí', 'si', 'SI', 'SÍ')
                      AND (retirada = 0 OR retirada = 'No' OR retirada IS NULL OR retirada = '')
                      AND (estado_contable IS NULL OR estado_contable != 'Archivada')
                      AND local IN ({placeholders})
                """, tuple(available_locales))
            else:
                # Fallback si no hay locales disponibles
                cur.execute("""
                    SELECT 0 as total
                """)
        else:
            # Auditor: todos los locales
            cur.execute("""
                SELECT COUNT(*) as total
                FROM remesas_trns
                WHERE retirada NOT IN (1, 'Si', 'Sí', 'sí', 'si', 'SI', 'SÍ')
                  AND (retirada = 0 OR retirada = 'No' OR retirada IS NULL OR retirada = '')
                  AND (estado_contable IS NULL OR estado_contable != 'Archivada')
            """)

        row = cur.fetchone()
        total = row['total'] if row else 0

        cur.close()
        conn.close()

        return jsonify(success=True, total=total)

    except Exception as e:
        print("❌ ERROR contador_remesas_no_retiradas:", e)
        return jsonify(success=False, msg=str(e)), 500


# ===========================
# AUDITORÍA DE REMESAS - TRAZABILIDAD COMPLETA
# Solo accesible para admin_tesoreria (nivel 8)
# ===========================

@app.route('/auditoria-remesas')
@login_required
@role_min_required(8)  # Solo admin_tesoreria
def auditoria_remesas_page():
    """
    Página de auditoría completa de remesas.
    Muestra todos los cambios registrados en remesas_trns.
    """
    return render_template('auditoria_remesas.html')


@app.route('/api/auditoria-remesas/listar', methods=['GET'])
@login_required
@role_min_required(8)
def api_auditoria_remesas_listar():
    """
    Lista todos los registros de auditoría de remesas_trns con filtros.

    Query params:
    - nro_remesa (opcional): filtrar por número de remesa
    - precinto (opcional): filtrar por precinto
    - local (opcional): filtrar por local
    - fecha_desde (opcional): filtro de fecha desde (changed_at)
    - fecha_hasta (opcional): filtro de fecha hasta (changed_at)
    """
    try:
        conn = get_db_connection()
        cur = conn.cursor(dictionary=True)

        # Obtener filtros
        nro_remesa = request.args.get('nro_remesa', '').strip()
        precinto = request.args.get('precinto', '').strip()
        local = request.args.get('local', '').strip()
        fecha_desde = request.args.get('fecha_desde', '').strip()
        fecha_hasta = request.args.get('fecha_hasta', '').strip()

        # Construir query base
        # La tabla auditoria tiene: fecha_hora, usuario, accion, tabla, registro_id,
        # datos_anteriores, datos_nuevos, descripcion
        query_parts = ["""
            SELECT
                a.id,
                DATE_FORMAT(a.fecha_hora, '%Y-%m-%d %H:%i:%s') as fecha_hora,
                a.usuario,
                a.usuario_email,
                a.usuario_nivel,
                a.usuario_ip,
                a.local as local_auditoria,
                a.accion,
                a.tabla,
                a.registro_id,
                a.datos_anteriores,
                a.datos_nuevos,
                a.datos_cambios,
                a.descripcion,
                a.endpoint
            FROM auditoria a
            WHERE a.tabla = 'remesas_trns'
        """]

        params = []

        # Filtros específicos (búsqueda en descripcion o datos JSON)
        if nro_remesa:
            query_parts.append("""
                AND (
                    a.descripcion LIKE %s
                    OR JSON_EXTRACT(a.datos_anteriores, '$.nro_remesa') = %s
                    OR JSON_EXTRACT(a.datos_nuevos, '$.nro_remesa') = %s
                )
            """)
            like_pattern = f"%{nro_remesa}%"
            params.extend([like_pattern, nro_remesa, nro_remesa])

        if precinto:
            query_parts.append("""
                AND (
                    a.descripcion LIKE %s
                    OR JSON_EXTRACT(a.datos_anteriores, '$.precinto') = %s
                    OR JSON_EXTRACT(a.datos_nuevos, '$.precinto') = %s
                )
            """)
            like_pattern = f"%{precinto}%"
            params.extend([like_pattern, precinto, precinto])

        if local:
            query_parts.append("""
                AND (
                    a.local = %s
                    OR a.descripcion LIKE %s
                    OR JSON_EXTRACT(a.datos_anteriores, '$.local') = %s
                    OR JSON_EXTRACT(a.datos_nuevos, '$.local') = %s
                )
            """)
            like_pattern = f"%{local}%"
            params.extend([local, like_pattern, local, local])

        # Filtros de fecha
        if fecha_desde:
            query_parts.append("AND DATE(a.fecha_hora) >= %s")
            params.append(fecha_desde)

        if fecha_hasta:
            query_parts.append("AND DATE(a.fecha_hora) <= %s")
            params.append(fecha_hasta)

        # Ordenar descendentemente (más recientes primero)
        query_parts.append("ORDER BY a.fecha_hora DESC")

        # Limitar resultados para performance
        query_parts.append("LIMIT 1000")

        # Ejecutar query
        query = " ".join(query_parts)
        print(f"🔍 Query auditoría: {query}")
        print(f"📊 Params: {params}")
        print(f"📊 Cantidad de params: {len(params)}")

        # Ejecutar con params solo si hay alguno
        if params:
            cur.execute(query, tuple(params))
        else:
            cur.execute(query)

        registros = cur.fetchall()

        cur.close()
        conn.close()

        print(f"✅ {len(registros)} registros de auditoría encontrados")

        return jsonify(success=True, registros=registros)

    except Exception as e:
        print("❌ ERROR api_auditoria_remesas_listar:", e)
        import traceback
        traceback.print_exc()
        return jsonify(success=False, msg=str(e)), 500


# ===========================
# GESTIÓN DE USUARIOS DE TESORERÍA
# Solo accesible para admin_anticipos (nivel 6) y admin_tesoreria (nivel 8)
# ===========================

@app.route('/gestion-usuarios-tesoreria')
@login_required
@role_min_required(6)  # admin_anticipos y superiores
def gestion_usuarios_tesoreria():
    """
    Página de gestión de usuarios de tesorería.
    Accesible para:
    - admin_anticipos (nivel 6): puede crear y eliminar usuarios de tesorería
    - admin_tesoreria (nivel 8): puede gestionar usuarios de tesorería
    """
    return render_template('gestion_usuarios_tesoreria.html')


@app.route('/api/usuarios-tesoreria/listar', methods=['GET'])
@login_required
@role_min_required(6)
def api_usuarios_tesoreria_listar():
    """
    Lista todos los usuarios con rol 'tesoreria' (nivel 7) y 'admin_tesoreria' (nivel 8).
    Solo accesible para admin_anticipos (nivel 6) y admin_tesoreria (nivel 8).
    """
    conn = get_db_connection()
    cur = conn.cursor(dictionary=True)

    try:
        cur.execute("""
            SELECT
                u.id,
                u.username,
                r.name as role,
                r.level as role_level,
                u.local,
                u.society,
                u.status,
                u.first_login,
                u.created_at
            FROM users u
            JOIN roles r ON u.role_id = r.id
            WHERE r.name IN ('tesoreria', 'admin_tesoreria')
            ORDER BY r.level DESC, u.created_at DESC
        """)

        users = cur.fetchall() or []
        cur.close()
        conn.close()

        return jsonify(success=True, users=users)

    except Exception as e:
        try:
            cur.close()
        except:
            pass
        try:
            conn.close()
        except:
            pass
        return jsonify(success=False, msg=str(e)), 500


@app.route('/api/usuarios-tesoreria/crear', methods=['POST'])
@login_required
@role_min_required(6)
def api_usuarios_tesoreria_crear():
    """
    Crea un nuevo usuario de tesorería.
    Solo admin_anticipos (nivel 6) puede crear usuarios con rol 'tesoreria' (nivel 7).
    Solo admin_tesoreria (nivel 8) puede crear otros admin_tesoreria.
    """
    data = request.get_json() or {}
    username = data.get('username', '').strip()
    password = data.get('password', '').strip()
    rol = data.get('rol', '').strip()  # 'tesoreria' o 'admin_tesoreria'
    local = data.get('local', 'TESORERIA').strip()

    # Validación básica
    if not (username and password and rol):
        return jsonify(success=False, msg='Faltan datos requeridos'), 400

    user_level = get_user_level()

    # Validar permisos según nivel
    if user_level == 6 and rol != 'tesoreria':
        return jsonify(success=False, msg='Solo podés crear usuarios de tesorería (nivel 7)'), 403
    elif user_level < 8 and rol == 'admin_tesoreria':
        return jsonify(success=False, msg='Solo admin_tesoreria puede crear otros admin_tesoreria'), 403

    # Validar que el rol exista
    if rol not in ('tesoreria', 'admin_tesoreria'):
        return jsonify(success=False, msg='Rol inválido'), 400

    try:
        conn = get_db_connection()
        cur = conn.cursor(dictionary=True)

        # Verificar que el username no exista
        cur.execute("SELECT id FROM users WHERE username = %s", (username,))
        if cur.fetchone():
            cur.close()
            conn.close()
            return jsonify(success=False, msg='El nombre de usuario ya existe'), 400

        # Obtener role_id
        cur.execute("SELECT id FROM roles WHERE name = %s LIMIT 1", (rol,))
        role_row = cur.fetchone()
        if not role_row:
            cur.close()
            conn.close()
            return jsonify(success=False, msg=f'No se encontró el rol: {rol}'), 404

        role_id = role_row['id']

        # Crear usuario
        cur.execute("""
            INSERT INTO users (username, password, role_id, local, society, status, first_login, created_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, NOW())
        """, (username, password, role_id, local, 'TODOS', 'active', 1))

        conn.commit()
        cur.close()
        conn.close()

        return jsonify(success=True, msg='Usuario de tesorería creado exitosamente')

    except Exception as e:
        try:
            conn.rollback()
        except:
            pass
        try:
            cur.close()
        except:
            pass
        try:
            conn.close()
        except:
            pass
        return jsonify(success=False, msg=str(e)), 500


@app.route('/api/usuarios-tesoreria/eliminar/<int:user_id>', methods=['DELETE'])
@login_required
@role_min_required(6)
def api_usuarios_tesoreria_eliminar(user_id):
    """
    Elimina un usuario de tesorería.
    Solo admin_anticipos (nivel 6) y admin_tesoreria (nivel 8) pueden eliminar.
    """
    try:
        conn = get_db_connection()
        cur = conn.cursor(dictionary=True)

        # Verificar que el usuario existe y es de tesorería
        cur.execute("""
            SELECT u.id, r.name as role, r.level
            FROM users u
            JOIN roles r ON u.role_id = r.id
            WHERE u.id = %s
        """, (user_id,))

        user = cur.fetchone()
        if not user:
            cur.close()
            conn.close()
            return jsonify(success=False, msg='Usuario no encontrado'), 404

        if user['role'] not in ('tesoreria', 'admin_tesoreria'):
            cur.close()
            conn.close()
            return jsonify(success=False, msg='El usuario no es de tesorería'), 400

        # Eliminar usuario
        cur.execute("DELETE FROM users WHERE id = %s", (user_id,))
        conn.commit()
        cur.close()
        conn.close()

        return jsonify(success=True, msg='Usuario eliminado exitosamente')

    except Exception as e:
        try:
            conn.rollback()
        except:
            pass
        try:
            cur.close()
        except:
            pass
        try:
            conn.close()
        except:
            pass
        return jsonify(success=False, msg=str(e)), 500


@app.route('/api/usuarios-tesoreria/resetear-password/<int:user_id>', methods=['POST'])
@login_required
@role_min_required(6)
def api_usuarios_tesoreria_resetear_password(user_id):
    """
    Resetea la contraseña de un usuario de tesorería.
    """
    data = request.get_json() or {}
    new_password = data.get('password', '').strip()

    if not new_password:
        return jsonify(success=False, msg='La contraseña es requerida'), 400

    try:
        conn = get_db_connection()
        cur = conn.cursor(dictionary=True)

        # Verificar que el usuario existe y es de tesorería
        cur.execute("""
            SELECT u.id, r.name as role
            FROM users u
            JOIN roles r ON u.role_id = r.id
            WHERE u.id = %s
        """, (user_id,))

        user = cur.fetchone()
        if not user:
            cur.close()
            conn.close()
            return jsonify(success=False, msg='Usuario no encontrado'), 404

        if user['role'] not in ('tesoreria', 'admin_tesoreria'):
            cur.close()
            conn.close()
            return jsonify(success=False, msg='El usuario no es de tesorería'), 400

        # Actualizar password y forzar cambio en primer login
        cur.execute("""
            UPDATE users
            SET password = %s, first_login = 1
            WHERE id = %s
        """, (new_password, user_id))

        conn.commit()
        cur.close()
        conn.close()

        return jsonify(success=True, msg='Contraseña reseteada. El usuario deberá cambiarla en el primer login.')

    except Exception as e:
        try:
            conn.rollback()
        except:
            pass
        try:
            cur.close()
        except:
            pass
        try:
            conn.close()
        except:
            pass
        return jsonify(success=False, msg=str(e)), 500



# ===========================
# REMESAS RETIRADAS - VISTA HISTÓRICA
# ===========================

@app.route('/remesas-retiradas')
@login_required
@role_min_required(2)  # Encargados (nivel 2+) y auditores (nivel 3+)
def remesas_retiradas_page():
    """
    Página de visualización de remesas retiradas (historial).
    - Encargados: ven solo su local, ordenadas descendentemente
    - Auditores: ven todos los locales con filtros
    """
    return render_template('remesas_retiradas.html')


@app.route('/api/remesas-retiradas/listar', methods=['GET'])
@login_required
@role_min_required(2)
def listar_remesas_retiradas():
    """
    Lista remesas que ya fueron retiradas (retirada = 1 o 'Sí').
    - Encargados: solo ven su local
    - Auditores: ven todos los locales (con filtro opcional)

    Query params:
    - local (opcional): filtrar por local (solo auditores)
    - fecha_desde (opcional): filtro de fecha de caja desde
    - fecha_hasta (opcional): filtro de fecha de caja hasta
    - fecha_retiro_desde (opcional): filtro de fecha de retiro desde
    - fecha_retiro_hasta (opcional): filtro de fecha de retiro hasta
    """
    try:
        conn = get_db_connection()
        cur = conn.cursor(dictionary=True)

        # Obtener nivel del usuario
        user_id = session.get('user_id')
        cur.execute("SELECT role_id FROM users WHERE id = %s", (user_id,))
        user_row = cur.fetchone()
        if not user_row:
            cur.close()
            conn.close()
            return jsonify(success=False, msg="Usuario no encontrado"), 404

        cur.execute("SELECT level FROM roles WHERE id = %s", (user_row['role_id'],))
        role_row = cur.fetchone()
        user_level = role_row['level'] if role_row else 0

        # Obtener filtros de query params
        filtro_local = request.args.get('local', '').strip()
        filtro_fecha_desde = request.args.get('fecha_desde', '').strip()
        filtro_fecha_hasta = request.args.get('fecha_hasta', '').strip()
        filtro_retiro_desde = request.args.get('fecha_retiro_desde', '').strip()
        filtro_retiro_hasta = request.args.get('fecha_retiro_hasta', '').strip()

        # Construir query base
        query_parts = ["""
            SELECT
                id,
                DATE_FORMAT(fecha, '%Y-%m-%d') as fecha,
                local,
                caja,
                turno,
                nro_remesa,
                precinto,
                monto,
                DATE_FORMAT(fecha_retirada, '%Y-%m-%d') as fecha_retirada,
                retirada_por,
                estado_contable
            FROM remesas_trns
            WHERE retirada IN (1, 'Si', 'Sí', 'sí', 'si', 'SI', 'SÍ')
              AND estado_contable IN ('TRAN', 'Contabilizada')
        """]

        params = []

        # Filtrar por local según nivel de usuario
        if user_level < 3:
            # Encargado: todos sus locales asignados
            available_locales = session.get('available_locales', [])
            if available_locales:
                placeholders = ','.join(['%s'] * len(available_locales))
                query_parts.append(f"AND local IN ({placeholders})")
                params.extend(available_locales)
        else:
            # Auditor: filtrar por local si se especifica
            if filtro_local:
                query_parts.append("AND local = %s")
                params.append(filtro_local)

        # Filtros de fecha de caja
        if filtro_fecha_desde:
            query_parts.append("AND fecha >= %s")
            params.append(filtro_fecha_desde)

        if filtro_fecha_hasta:
            query_parts.append("AND fecha <= %s")
            params.append(filtro_fecha_hasta)

        # Filtros de fecha de retiro
        if filtro_retiro_desde:
            query_parts.append("AND fecha_retirada >= %s")
            params.append(filtro_retiro_desde)

        if filtro_retiro_hasta:
            query_parts.append("AND fecha_retirada <= %s")
            params.append(filtro_retiro_hasta)

        # Ordenar descendentemente por fecha_retirada (más recientes primero)
        query_parts.append("ORDER BY fecha_retirada DESC, fecha DESC")

        # Ejecutar query
        query = " ".join(query_parts)
        print(f"🔍 Query remesas retiradas: {query}")
        print(f"📊 Params: {params}")

        cur.execute(query, tuple(params))
        remesas = cur.fetchall()

        cur.close()
        conn.close()

        print(f"✅ {len(remesas)} remesas retiradas encontradas")

        return jsonify(success=True, remesas=remesas)

    except Exception as e:
        print("❌ ERROR listar_remesas_retiradas:", e)
        return jsonify(success=False, msg=str(e)), 500


@app.route('/api/locales-lista', methods=['GET'])
@login_required
def listar_locales():
    """
    Devuelve lista de locales únicos para filtros.
    """
    try:
        conn = get_db_connection()
        cur = conn.cursor()

        cur.execute("SELECT DISTINCT local FROM remesas_trns WHERE local IS NOT NULL AND local != '' ORDER BY local")
        rows = cur.fetchall()

        cur.close()
        conn.close()

        locales = [row[0] for row in rows]

        return jsonify(success=True, locales=locales)

    except Exception as e:
        print("❌ ERROR listar_locales:", e)
        return jsonify(success=False, msg=str(e)), 500

@app.route('/api/user/locales', methods=['GET'])
@login_required
def get_current_user_locales_endpoint():
    """
    Retorna los locales disponibles para el usuario actual.
    Usado por el frontend para mostrar el selector de locales.
    """
    user_id = session.get('user_id')
    if not user_id:
        return jsonify({'ok': False, 'msg': 'No autenticado'}), 401

    locales = session.get('available_locales', [])
    current_local = get_local_param()

    return jsonify({
        'ok': True,
        'locales': locales,
        'current_local': current_local
    })


@app.route('/api/cambiar-local', methods=['POST'])
@login_required
def cambiar_local():
    """
    Cambia el local del usuario en la sesión y retorna los datos del nuevo local
    (turnos, cantidad de cajas, society).
    Solo permite cambiar a locales que el usuario tiene asignados.
    """
    data = request.get_json() or {}
    nuevo_local = data.get('local', '').strip()

    if not nuevo_local:
        return jsonify({'success': False, 'msg': 'Local requerido'}), 400

    # Validar que el usuario tenga acceso a este local
    available_locales = session.get('available_locales', [])
    if nuevo_local not in available_locales:
        return jsonify({'success': False, 'msg': 'No tenés acceso a este local'}), 403

    try:
        # Actualizar sesión
        session['local'] = nuevo_local

        # Obtener datos del nuevo local
        conn = get_db_connection()
        cur = conn.cursor(dictionary=True)

        # Cantidad de cajas
        cur.execute("SELECT cantidad_cajas FROM locales WHERE local = %s LIMIT 1", (nuevo_local,))
        local_info = cur.fetchone()
        cantidad_cajas = int(local_info.get('cantidad_cajas', 1)) if local_info else 1

        # Turnos
        cur.execute("SELECT turnos FROM locales WHERE local = %s", (nuevo_local,))
        turnos = [row['turnos'] for row in cur.fetchall()] or ['UNI']

        cur.close()
        conn.close()

        return jsonify({
            'success': True,
            'local': nuevo_local,
            'cantidad_cajas': cantidad_cajas,
            'turnos': turnos
        })

    except Exception as e:
        print(f"Error en cambiar_local: {e}")
        return jsonify({'success': False, 'msg': f'Error al cambiar local: {str(e)}'}), 500


# ============================================================
#  SOPORTE - Panel de Desarrollo
# ============================================================

# --- Auto-migración: asegurar que auditoria.accion sea VARCHAR(50) ---
# La columna era ENUM y no aceptaba acciones nuevas como REOPEN_BOX, etc.
def _migrate_auditoria_accion():
    try:
        conn = get_db_connection()
        cur = conn.cursor(dictionary=True)
        cur.execute("""
            SELECT COLUMN_TYPE FROM INFORMATION_SCHEMA.COLUMNS
            WHERE TABLE_SCHEMA = DATABASE()
              AND TABLE_NAME = 'auditoria'
              AND COLUMN_NAME = 'accion'
        """)
        row = cur.fetchone()
        cur.close()
        if row and 'enum' in (row.get('COLUMN_TYPE') or '').lower():
            cur2 = conn.cursor()
            cur2.execute("ALTER TABLE auditoria MODIFY COLUMN accion VARCHAR(50) NOT NULL")
            conn.commit()
            cur2.close()
            print("[MIGRATE] ✓ auditoria.accion cambiada de ENUM a VARCHAR(50)")
        else:
            print("[MIGRATE] auditoria.accion ya es VARCHAR, no requiere cambio")
        conn.close()
    except Exception as e:
        print(f"[MIGRATE] ✗ Error migrando auditoria.accion: {e}")

_migrate_auditoria_accion()
# --- Fin auto-migración ---

@app.route('/soporte', endpoint='soporte_page')
@login_required
@role_min_required(10)
def soporte_page():
    return render_template('soporte.html')


@app.route('/api/soporte/estado', methods=['GET'])
@login_required
@role_min_required(10)
def api_soporte_estado():
    """Estado completo de un local para una fecha: cajas, cierre, auditoría."""
    local = request.args.get('local', '').strip()
    fecha = request.args.get('fecha', '').strip()
    if not local or not fecha:
        return jsonify(success=False, msg='Faltan local y fecha'), 400

    f = _normalize_fecha(fecha)
    if not f:
        return jsonify(success=False, msg='Fecha inválida'), 400

    conn = get_db_connection()
    cur = conn.cursor(dictionary=True)
    try:
        # Cajas
        cur.execute("""
            SELECT caja, turno, estado, cerrada_por, cerrada_en, observacion
            FROM cajas_estado
            WHERE local=%s AND DATE(fecha_operacion)=%s
            ORDER BY caja, turno
        """, (local, f))
        cajas = cur.fetchall()
        for c in cajas:
            if c.get('cerrada_en') and hasattr(c['cerrada_en'], 'isoformat'):
                c['cerrada_en'] = c['cerrada_en'].isoformat()

        # Cierre local
        cur.execute("""
            SELECT estado, closed_by, closed_at
            FROM cierres_locales
            WHERE local=%s AND DATE(fecha)=%s
            LIMIT 1
        """, (local, f))
        cierre = cur.fetchone()
        if cierre and cierre.get('closed_at') and hasattr(cierre['closed_at'], 'isoformat'):
            cierre['closed_at'] = cierre['closed_at'].isoformat()

        # Auditoría
        cur.execute("""
            SELECT id, auditado_por, fecha_auditoria, observaciones
            FROM locales_auditados
            WHERE local=%s AND DATE(fecha)=%s
            LIMIT 1
        """, (local, f))
        audit = cur.fetchone()
        if audit and audit.get('fecha_auditoria') and hasattr(audit['fecha_auditoria'], 'isoformat'):
            audit['fecha_auditoria'] = audit['fecha_auditoria'].isoformat()

        return jsonify(
            success=True,
            cajas=cajas or [],
            local_cerrado=bool(cierre and cierre['estado'] == 0),
            cierre_local=cierre,
            auditado=bool(audit),
            auditoria_info=audit
        )
    except Exception as e:
        return jsonify(success=False, msg=str(e)), 500
    finally:
        try: cur.close()
        except Exception: pass
        try: conn.close()
        except Exception: pass


@app.route('/api/soporte/reabrir_caja', methods=['POST'])
@login_required
@role_min_required(10)
def api_soporte_reabrir_caja():
    """Reabre una caja cerrada. Requiere motivo obligatorio. Queda en auditoría."""
    data = request.get_json() or {}
    local  = (data.get('local') or '').strip()
    caja   = (data.get('caja') or '').strip()
    fecha  = (data.get('fecha') or '').strip()
    turno  = (data.get('turno') or '').strip()
    motivo = (data.get('motivo') or '').strip()

    if not all([local, caja, fecha, turno]):
        return jsonify(success=False, msg='Faltan parámetros: local, caja, fecha, turno'), 400
    if not motivo:
        return jsonify(success=False, msg='El motivo es obligatorio para reabrir una caja'), 400

    f = _normalize_fecha(fecha)
    if not f:
        return jsonify(success=False, msg='Fecha inválida'), 400

    conn = get_db_connection()
    cur = conn.cursor(dictionary=True)
    try:
        cur.execute("""
            SELECT id, estado, cerrada_por, cerrada_en, observacion
            FROM cajas_estado
            WHERE local=%s AND caja=%s AND DATE(fecha_operacion)=%s AND turno=%s
            LIMIT 1
        """, (local, caja, f, turno))
        row = cur.fetchone()

        if not row:
            return jsonify(success=False, msg='No se encontró estado de caja para esos parámetros'), 404
        if row['estado'] == 1:
            return jsonify(success=False, msg='La caja ya está abierta'), 409

        datos_anteriores = {k: (v.isoformat() if hasattr(v, 'isoformat') else v) for k, v in row.items()}

        cur.execute("""
            UPDATE cajas_estado
            SET estado = 1, cerrada_en = NULL, cerrada_por = NULL
            WHERE id = %s
        """, (row['id'],))
        conn.commit()
        cur.close()

        registrar_auditoria(
            conn=conn,
            accion='REOPEN_BOX',
            tabla='cajas_estado',
            registro_id=row['id'],
            datos_anteriores=datos_anteriores,
            datos_nuevos={'estado': 1, 'motivo_reapertura': motivo},
            descripcion=f"Reapertura de caja {caja} turno {turno} en {local} ({f}). Motivo: {motivo}",
            contexto_override={'local': local, 'caja': caja, 'fecha_operacion': str(f), 'turno': turno}
        )

        return jsonify(success=True, msg=f'Caja {caja} (turno {turno}) reabierta correctamente')

    except Exception as e:
        try: conn.rollback()
        except Exception: pass
        return jsonify(success=False, msg=str(e)), 500
    finally:
        try: cur.close()
        except Exception: pass
        try: conn.close()
        except Exception: pass


@app.route('/api/soporte/reabrir_local', methods=['POST'])
@login_required
@role_min_required(10)
def api_soporte_reabrir_local():
    """Reabre un local cerrado. Requiere que NO esté auditado. Motivo obligatorio."""
    data = request.get_json() or {}
    local  = (data.get('local') or '').strip()
    fecha  = (data.get('fecha') or '').strip()
    motivo = (data.get('motivo') or '').strip()

    if not all([local, fecha]):
        return jsonify(success=False, msg='Faltan parámetros: local y fecha'), 400
    if not motivo:
        return jsonify(success=False, msg='El motivo es obligatorio para reabrir un local'), 400

    f = _normalize_fecha(fecha)
    if not f:
        return jsonify(success=False, msg='Fecha inválida'), 400

    conn = get_db_connection()
    cur = conn.cursor(dictionary=True)
    try:
        # No permitir reabrir si aún está auditado
        if is_local_auditado(conn, local, f):
            return jsonify(success=False,
                msg='No se puede reabrir un local que aún está AUDITADO. Primero des-auditá el local.'), 409

        cur.execute("""
            SELECT * FROM cierres_locales
            WHERE local=%s AND DATE(fecha)=%s
            LIMIT 1
        """, (local, f))
        row = cur.fetchone()

        if not row:
            return jsonify(success=False, msg='No hay registro de cierre para este local/fecha'), 404
        if row.get('estado') != 0:
            return jsonify(success=False, msg='El local no está cerrado'), 409

        datos_anteriores = {k: (v.isoformat() if hasattr(v, 'isoformat') else v) for k, v in row.items()}

        # Reabrir
        cur.execute("""
            UPDATE cierres_locales SET estado = 1
            WHERE local=%s AND DATE(fecha)=%s
        """, (local, f))

        # Revertir estado='ok' en tablas operativas
        tablas_operativas = [
            'remesas_trns', 'mercadopago_trns', 'tarjetas_trns',
            'gastos_trns', 'rappi_trns', 'pedidosya_trns',
            'ventas_base', 'ventas_z', 'tips_tarjetas',
        ]
        for tabla in tablas_operativas:
            try:
                cur.execute(f"UPDATE {tabla} SET estado=NULL WHERE local=%s AND DATE(fecha)=%s AND estado='ok'", (local, f))
            except Exception:
                pass

        conn.commit()
        cur.close()

        registrar_auditoria(
            conn=conn,
            accion='REOPEN_LOCAL',
            tabla='cierres_locales',
            registro_id=row.get('id'),
            datos_anteriores=datos_anteriores,
            datos_nuevos={'estado': 1, 'motivo_reapertura': motivo},
            descripcion=f"Reapertura de local {local} ({f}). Motivo: {motivo}",
            contexto_override={'local': local, 'fecha_operacion': str(f)}
        )

        return jsonify(success=True, msg=f'Local {local} reabierto correctamente para {f}')

    except Exception as e:
        try: conn.rollback()
        except Exception: pass
        return jsonify(success=False, msg=str(e)), 500
    finally:
        try: cur.close()
        except Exception: pass
        try: conn.close()
        except Exception: pass


@app.route('/api/soporte/desauditar_local', methods=['POST'])
@login_required
@role_min_required(10)
def api_soporte_desauditar_local():
    """Des-audita un local. NO revierte la sync con Oppen. Motivo obligatorio."""
    data = request.get_json() or {}
    local  = (data.get('local') or '').strip()
    fecha  = (data.get('fecha') or '').strip()
    motivo = (data.get('motivo') or '').strip()

    if not all([local, fecha]):
        return jsonify(success=False, msg='Faltan parámetros: local y fecha'), 400
    if not motivo:
        return jsonify(success=False, msg='El motivo es obligatorio para des-auditar un local'), 400

    f = _normalize_fecha(fecha)
    if not f:
        return jsonify(success=False, msg='Fecha inválida'), 400

    conn = get_db_connection()
    cur = conn.cursor(dictionary=True)
    try:
        cur.execute("""
            SELECT * FROM locales_auditados
            WHERE local=%s AND DATE(fecha)=%s
            LIMIT 1
        """, (local, f))
        row = cur.fetchone()

        if not row:
            return jsonify(success=False, msg='Este local no está marcado como auditado para esta fecha'), 404

        datos_anteriores = {k: (v.isoformat() if hasattr(v, 'isoformat') else v) for k, v in row.items()}
        audit_id = row['id']

        cur.execute("DELETE FROM locales_auditados WHERE id = %s", (audit_id,))
        conn.commit()
        cur.close()

        registrar_auditoria(
            conn=conn,
            accion='UNAUDIT_LOCAL',
            tabla='locales_auditados',
            registro_id=audit_id,
            datos_anteriores=datos_anteriores,
            datos_nuevos=None,
            descripcion=f"Des-auditoria de {local} ({f}). Habia sido auditado por {row.get('auditado_por', '?')}. Motivo: {motivo}",
            contexto_override={'local': local, 'fecha_operacion': str(f)}
        )

        return jsonify(
            success=True,
            msg=f'Local {local} des-auditado para {f}. NOTA: La sincronización con Oppen NO fue revertida.'
        )

    except Exception as e:
        try: conn.rollback()
        except Exception: pass
        return jsonify(success=False, msg=str(e)), 500
    finally:
        try: cur.close()
        except Exception: pass
        try: conn.close()
        except Exception: pass


@app.route('/api/soporte/crear_caja', methods=['POST'])
@login_required
@role_min_required(10)
def api_soporte_crear_caja():
    """Crea una caja abierta (estado=1) para un local/fecha/turno. Motivo obligatorio. Queda en auditoría."""
    data = request.get_json() or {}
    local  = (data.get('local') or '').strip()
    caja   = (data.get('caja') or '').strip()
    fecha  = (data.get('fecha') or '').strip()
    turno  = (data.get('turno') or '').strip()
    motivo = (data.get('motivo') or '').strip()

    if not all([local, caja, fecha, turno]):
        return jsonify(success=False, msg='Faltan parámetros: local, caja, fecha, turno'), 400
    if not motivo:
        return jsonify(success=False, msg='El motivo es obligatorio para crear una caja'), 400

    f = _normalize_fecha(fecha)
    if not f:
        return jsonify(success=False, msg='Fecha inválida'), 400

    conn = get_db_connection()
    cur = conn.cursor(dictionary=True)
    try:
        # Verificar que no exista ya
        cur.execute("""
            SELECT id, estado FROM cajas_estado
            WHERE local=%s AND caja=%s AND DATE(fecha_operacion)=%s AND turno=%s
            LIMIT 1
        """, (local, caja, f, turno))
        row = cur.fetchone()

        if row:
            estado_txt = 'abierta' if row['estado'] == 1 else 'cerrada'
            return jsonify(success=False, msg=f'Ya existe la caja {caja} / {turno} para esta fecha (está {estado_txt})'), 409

        cur.execute("""
            INSERT INTO cajas_estado (local, caja, fecha_operacion, turno, estado)
            VALUES (%s, %s, %s, %s, 1)
        """, (local, caja, f, turno))
        new_id = cur.lastrowid
        conn.commit()
        cur.close()

        registrar_auditoria(
            conn=conn,
            accion='CREATE_BOX',
            tabla='cajas_estado',
            registro_id=new_id,
            datos_anteriores=None,
            datos_nuevos={'local': local, 'caja': caja, 'fecha_operacion': str(f), 'turno': turno, 'estado': 1, 'motivo': motivo},
            descripcion=f"Creacion de caja {caja} turno {turno} en {local} ({f}). Motivo: {motivo}",
            contexto_override={'local': local, 'caja': caja, 'fecha_operacion': str(f), 'turno': turno}
        )

        return jsonify(success=True, msg=f'Caja {caja} ({turno}) creada correctamente para {local} el {f}')

    except Exception as e:
        try: conn.rollback()
        except Exception: pass
        return jsonify(success=False, msg=str(e)), 500
    finally:
        try: cur.close()
        except Exception: pass
        try: conn.close()
        except Exception: pass


# ========================================================================
#  PANEL DE CONTROL – Dashboard de estados y anomalías
# ========================================================================

@app.route('/panel-control')
@login_required
@role_min_required(3)
def panel_control_page():
    return render_template('panel_control.html')


@app.route('/api/panel-control/grid', methods=['GET'])
@login_required
@role_min_required(3)
def api_panel_control_grid():
    """Devuelve grilla de estados por local/fecha + anomalías."""
    from datetime import date, timedelta
    from collections import defaultdict

    hoy = date.today()
    raw_hasta = request.args.get('fecha_hasta', hoy.isoformat())
    raw_desde = request.args.get('fecha_desde', (hoy - timedelta(days=6)).isoformat())

    try:
        fecha_hasta = datetime.strptime(raw_hasta, "%Y-%m-%d").date()
    except (ValueError, TypeError):
        fecha_hasta = hoy
    try:
        fecha_desde = datetime.strptime(raw_desde, "%Y-%m-%d").date()
    except (ValueError, TypeError):
        fecha_desde = hoy - timedelta(days=6)

    # Cap 90 días
    if (fecha_hasta - fecha_desde).days > 90:
        fecha_desde = fecha_hasta - timedelta(days=90)
    if fecha_desde > fecha_hasta:
        return jsonify(error="fecha_desde debe ser <= fecha_hasta"), 400

    conn = get_db_connection()
    cur = conn.cursor(dictionary=True)
    try:
        # 1. Locales activos (excluir Local_Test, Modulos, Recitales y otros eventos especiales)
        LOCALES_EXCLUIDOS = [
            'Local_Test',
            'Modulo 1', 'Modulo 2', 'Modulo 3', 'Modulo 4',
            'Ev Robleis 1', 'Ev Robleis 2', 'Ev Robleis 3',
            'Eventos Polo',
            'Fabric Dique',
            'Imagina Bocha Cumpleaños',
            'Imagina Bocha Web',
            'Catering NG',
            'Parrilla Take Away',
            'Heladeria AT Love',
            'Nomade',
            'Polo House',
        ]
        placeholders = ','.join(['%s'] * len(LOCALES_EXCLUIDOS))
        cur.execute(
            f"SELECT DISTINCT local FROM locales "
            f"WHERE local NOT IN ({placeholders}) "
            f"AND local NOT LIKE '%%Recital%%' "
            f"ORDER BY local",
            LOCALES_EXCLUIDOS
        )
        locales_activos = [r['local'] for r in cur.fetchall()]

        # 2. Generar rango de fechas en Python
        delta_days = (fecha_hasta - fecha_desde).days
        dates = [(fecha_desde + timedelta(days=i)).isoformat() for i in range(delta_days + 1)]

        # 3. Cierres en el rango
        cur.execute("""
            SELECT local, DATE(fecha) AS fecha, estado
            FROM cierres_locales
            WHERE DATE(fecha) BETWEEN %s AND %s
        """, (fecha_desde, fecha_hasta))
        cierres_map = {}
        for r in cur.fetchall():
            cierres_map[(r['local'], str(r['fecha']))] = int(r['estado'])

        # 4. Auditorías en el rango
        cur.execute("""
            SELECT local, DATE(fecha) AS fecha
            FROM locales_auditados
            WHERE DATE(fecha) BETWEEN %s AND %s
        """, (fecha_desde, fecha_hasta))
        auditados_set = set()
        for r in cur.fetchall():
            auditados_set.add((r['local'], str(r['fecha'])))

        # 5. Ventas por local/fecha en el rango
        cur.execute("""
            SELECT local, DATE(fecha) AS fecha, SUM(venta_total_sistema) AS venta_total
            FROM ventas_trns
            WHERE DATE(fecha) BETWEEN %s AND %s
            GROUP BY local, DATE(fecha)
        """, (fecha_desde, fecha_hasta))
        ventas_map = {}
        for r in cur.fetchall():
            ventas_map[(r['local'], str(r['fecha']))] = float(r['venta_total'] or 0)

        # 6. Promedios 30d para detección de anomalías (excluir ventana actual)
        cur.execute("""
            SELECT local,
                   AVG(daily_total) AS promedio_30d,
                   STDDEV(daily_total) AS stddev_30d
            FROM (
                SELECT local, DATE(fecha) AS dia, SUM(venta_total_sistema) AS daily_total
                FROM ventas_trns
                WHERE DATE(fecha) BETWEEN DATE_SUB(%s, INTERVAL 37 DAY)
                                      AND DATE_SUB(%s, INTERVAL 8 DAY)
                GROUP BY local, DATE(fecha)
            ) sub
            GROUP BY local
        """, (fecha_hasta, fecha_hasta))
        avg_map = {}
        for r in cur.fetchall():
            avg_map[r['local']] = {
                'promedio_30d': float(r['promedio_30d'] or 0),
                'stddev_30d': float(r['stddev_30d'] or 0)
            }

        # 7. Medios de cobro agrupados por local/fecha para calcular diferencia
        # Remesas: excluir las creadas por anticipos en efectivo (origen_anticipo_id NOT NULL).
        # Esas son remesas "espejo" del anticipo y NO son cobro real (misma lógica que Resumen Local)
        cur.execute("""
            SELECT local, DATE(fecha) AS fecha,
                   SUM(CASE WHEN divisa='USD' AND total_conversion IS NOT NULL THEN total_conversion ELSE monto END) AS total
            FROM remesas_trns
            WHERE DATE(fecha) BETWEEN %s AND %s
              AND (origen_anticipo_id IS NULL)
            GROUP BY local, DATE(fecha)
        """, (fecha_desde, fecha_hasta))
        remesas_map = defaultdict(float)
        for r in cur.fetchall():
            remesas_map[(r['local'], str(r['fecha']))] = float(r['total'] or 0)

        cur.execute("""
            SELECT local, DATE(fecha) AS fecha, SUM(monto) AS total
            FROM tarjetas_trns
            WHERE DATE(fecha) BETWEEN %s AND %s
            GROUP BY local, DATE(fecha)
        """, (fecha_desde, fecha_hasta))
        tarjetas_map = defaultdict(float)
        for r in cur.fetchall():
            tarjetas_map[(r['local'], str(r['fecha']))] = float(r['total'] or 0)

        cur.execute("""
            SELECT local, DATE(fecha) AS fecha, SUM(importe) AS total
            FROM mercadopago_trns
            WHERE DATE(fecha) BETWEEN %s AND %s AND UPPER(tipo)='NORMAL'
            GROUP BY local, DATE(fecha)
        """, (fecha_desde, fecha_hasta))
        mp_map = defaultdict(float)
        for r in cur.fetchall():
            mp_map[(r['local'], str(r['fecha']))] = float(r['total'] or 0)

        cur.execute("""
            SELECT local, DATE(fecha) AS fecha, SUM(monto) AS total
            FROM rappi_trns
            WHERE DATE(fecha) BETWEEN %s AND %s
            GROUP BY local, DATE(fecha)
        """, (fecha_desde, fecha_hasta))
        rappi_map = defaultdict(float)
        for r in cur.fetchall():
            rappi_map[(r['local'], str(r['fecha']))] = float(r['total'] or 0)

        cur.execute("""
            SELECT local, DATE(fecha) AS fecha, SUM(monto) AS total
            FROM pedidosya_trns
            WHERE DATE(fecha) BETWEEN %s AND %s
            GROUP BY local, DATE(fecha)
        """, (fecha_desde, fecha_hasta))
        pedidosya_map = defaultdict(float)
        for r in cur.fetchall():
            pedidosya_map[(r['local'], str(r['fecha']))] = float(r['total'] or 0)

        # CC = facturas_trns con tipo='CC' (viejo sistema) + cuentas_corrientes_trns 'ok' (nuevo)
        cur.execute("""
            SELECT local, DATE(fecha) AS fecha, SUM(monto) AS total
            FROM facturas_trns
            WHERE DATE(fecha) BETWEEN %s AND %s AND tipo='CC'
            GROUP BY local, DATE(fecha)
        """, (fecha_desde, fecha_hasta))
        cc_map = defaultdict(float)
        for r in cur.fetchall():
            cc_map[(r['local'], str(r['fecha']))] = float(r['total'] or 0)

        cur.execute("""
            SELECT local, DATE(fecha) AS fecha, SUM(monto) AS total
            FROM cuentas_corrientes_trns
            WHERE DATE(fecha) BETWEEN %s AND %s AND estado='ok'
            GROUP BY local, DATE(fecha)
        """, (fecha_desde, fecha_hasta))
        for r in cur.fetchall():
            cc_map[(r['local'], str(r['fecha']))] += float(r['total'] or 0)

        cur.execute("""
            SELECT local, DATE(fecha) AS fecha, SUM(monto) AS total
            FROM gastos_trns
            WHERE DATE(fecha) BETWEEN %s AND %s
            GROUP BY local, DATE(fecha)
        """, (fecha_desde, fecha_hasta))
        gastos_map = defaultdict(float)
        for r in cur.fetchall():
            gastos_map[(r['local'], str(r['fecha']))] = float(r['total'] or 0)

        cur.execute("""
            SELECT aec.local, DATE(aec.fecha) AS fecha, SUM(aec.importe_consumido) AS total
            FROM anticipos_estados_caja aec
            WHERE DATE(aec.fecha) BETWEEN %s AND %s
              AND aec.estado = 'consumido'
            GROUP BY aec.local, DATE(aec.fecha)
        """, (fecha_desde, fecha_hasta))
        anticipos_map = defaultdict(float)
        for r in cur.fetchall():
            anticipos_map[(r['local'], str(r['fecha']))] = float(r['total'] or 0)

        # Detección de anomalías - solo outliers verdaderos
        # Criterios muy estrictos: solo aparecen casos realmente graves
        ANOMALIA_DIFF_ABS = 5000000       # Diferencia cobrado-venta > $5M
        ANOMALIA_VENTA_ZSCORE = 4.0       # Venta a 4+ desviaciones estándar (outlier extremo)
        ANOMALIA_VENTA_PCT = 1.00         # Y además > 100% de diferencia vs promedio (el doble o más)
        ANOMALIA_VENTA_MIN_ABS = 5000000  # Y además > $5M de diferencia absoluta vs promedio

        def _check_anomalias(venta, diferencia, local_name):
            """Retorna lista de alertas (vacía si no hay anomalía). Solo outliers extremos."""
            alertas = []
            # 1. Diferencia cobrado vs venta descomunal (ej: cargaron 400M por error)
            if venta > 0 and abs(diferencia) >= ANOMALIA_DIFF_ABS:
                alertas.append(f"Diferencia ${diferencia:,.0f}")
            # 2. Venta totalmente fuera de rango vs promedio 30d
            avg_info = avg_map.get(local_name, {})
            prom = avg_info.get('promedio_30d', 0)
            std = avg_info.get('stddev_30d', 0)
            if prom > 0 and venta > 0 and std > 0:
                diff_abs = abs(venta - prom)
                pct_diff = diff_abs / prom
                zscore = diff_abs / std
                if zscore >= ANOMALIA_VENTA_ZSCORE and pct_diff >= ANOMALIA_VENTA_PCT and diff_abs >= ANOMALIA_VENTA_MIN_ABS:
                    signo = '+' if venta > prom else '-'
                    alertas.append(f"Venta inusual ({signo}{pct_diff*100:.0f}% vs promedio)")
            return alertas

        # 8. Armar grilla (3 estados: auditado, aprobado, sin_aprobar)
        grid_out = []
        anomalias = []
        hoy_str = hoy.isoformat()
        resumen_hoy = {'auditados': 0, 'aprobados': 0, 'sin_aprobar': 0}

        for local in locales_activos:
            celdas = {}
            for fecha_s in dates:
                key = (local, fecha_s)
                cierre_estado = cierres_map.get(key)  # None, 0, or 1
                auditado = key in auditados_set
                venta = ventas_map.get(key, 0)

                # Calcular diferencia (misma lógica que Resumen Local):
                # total_cobrado = efectivo + tarjetas + MP + rappi + pedidosya + CC + gastos + anticipos consumidos
                # (las remesas de anticipos ya se excluyen en la query de remesas_map)
                cobrado = (remesas_map.get(key, 0) + tarjetas_map.get(key, 0) +
                           mp_map.get(key, 0) + rappi_map.get(key, 0) +
                           pedidosya_map.get(key, 0) + cc_map.get(key, 0) +
                           gastos_map.get(key, 0) + anticipos_map.get(key, 0))
                # Calcular diferencia si hay venta O si hay cobros/anticipos (para reflejar movimiento real)
                if venta > 0 or cobrado > 0:
                    diferencia = cobrado - venta
                else:
                    diferencia = 0

                # Determinar estado (3 estados)
                # auditado = auditado/cargado en Oppen
                # aprobado = local cerrado, pendiente de auditoría
                # sin_aprobar = no cerró (con o sin venta, no importa)
                if auditado:
                    status = 'auditado'
                elif cierre_estado == 0:
                    status = 'aprobado'
                else:
                    status = 'sin_aprobar'

                celdas[fecha_s] = {
                    'status': status,
                    'venta_total': venta,
                    'diferencia': diferencia
                }

                # Alertas de anomalía (solo para la tabla, no afectan la grilla)
                if venta > 0:
                    alertas = _check_anomalias(venta, diferencia, local)
                    if alertas:
                        avg_info = avg_map.get(local, {})
                        anomalias.append({
                            'local': local,
                            'fecha': fecha_s,
                            'venta_total': venta,
                            'diferencia': diferencia,
                            'promedio_30d': avg_info.get('promedio_30d', 0),
                            'tipos': alertas
                        })

                # Resumen de hoy
                if fecha_s == hoy_str:
                    if status == 'auditado':
                        resumen_hoy['auditados'] += 1
                    elif status == 'aprobado':
                        resumen_hoy['aprobados'] += 1
                    else:
                        resumen_hoy['sin_aprobar'] += 1

            grid_out.append({'local': local, 'celdas': celdas})

        resumen_hoy['total_locales'] = len(locales_activos)

        return jsonify(
            dates=dates,
            grid=grid_out,
            anomalias=anomalias,
            resumen=resumen_hoy
        )

    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify(error=str(e)), 500
    finally:
        try: cur.close()
        except Exception: pass
        try: conn.close()
        except Exception: pass


# =============================================================================
# REPORTERIA - Ventas Extras (ajustes de venta para reporte gerencial)
# =============================================================================

@app.route('/ventas-extras', endpoint='ventas_extras_page')
@login_required
@role_min_required(9)
def ventas_extras_page():
    return render_template('ventas_extras.html')


@app.route('/api/ventas-extras', methods=['GET'])
@login_required
@role_min_required(9)
def api_ventas_extras_listar():
    local = (request.args.get('local') or '').strip()
    fecha_desde = (request.args.get('fecha_desde') or '').strip()
    fecha_hasta = (request.args.get('fecha_hasta') or '').strip()
    estado = (request.args.get('estado') or 'activo').strip()

    conn = get_db_connection()
    cur = conn.cursor(dictionary=True)
    try:
        sql = """
            SELECT id, local, fecha, monto, motivo, usuario,
                   created_at, updated_at, updated_by, motivo_edicion,
                   estado, deleted_at, deleted_by, motivo_eliminacion
            FROM ventas_extras
            WHERE 1=1
        """
        params = []
        if estado and estado != 'todos':
            sql += " AND estado = %s"
            params.append(estado)
        if local:
            sql += " AND local = %s"
            params.append(local)
        if fecha_desde:
            sql += " AND fecha >= %s"
            params.append(fecha_desde)
        if fecha_hasta:
            sql += " AND fecha <= %s"
            params.append(fecha_hasta)
        sql += " ORDER BY fecha DESC, id DESC"

        cur.execute(sql, tuple(params))
        rows = cur.fetchall() or []

        items = []
        total = 0.0
        for r in rows:
            r['fecha'] = r['fecha'].isoformat() if r.get('fecha') else None
            r['monto'] = float(r.get('monto') or 0)
            for k in ('created_at', 'updated_at', 'deleted_at'):
                if r.get(k):
                    r[k] = r[k].isoformat()
            items.append(r)
            if r['estado'] == 'activo':
                total += r['monto']

        return jsonify(success=True, items=items, total=total, count=len(items))
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify(success=False, msg=str(e)), 500
    finally:
        try: cur.close()
        except Exception: pass
        try: conn.close()
        except Exception: pass


@app.route('/api/ventas-extras', methods=['POST'])
@login_required
@role_min_required(9)
def api_ventas_extras_crear():
    data = request.get_json(silent=True) or {}
    local = (data.get('local') or '').strip()
    fecha = (data.get('fecha') or '').strip()
    monto_raw = data.get('monto')
    motivo = (data.get('motivo') or '').strip()

    if not local:
        return jsonify(success=False, msg='Local es obligatorio'), 400
    if not fecha:
        return jsonify(success=False, msg='Fecha es obligatoria'), 400
    if not motivo:
        return jsonify(success=False, msg='Motivo es obligatorio'), 400
    try:
        monto = float(monto_raw)
    except (TypeError, ValueError):
        return jsonify(success=False, msg='Monto inválido'), 400
    if monto == 0:
        return jsonify(success=False, msg='Monto no puede ser cero'), 400

    usuario = session.get('username', 'sistema')

    conn = get_db_connection()
    cur = conn.cursor()
    try:
        cur.execute("""
            INSERT INTO ventas_extras (local, fecha, monto, motivo, usuario, estado)
            VALUES (%s, %s, %s, %s, %s, 'activo')
        """, (local, fecha, monto, motivo, usuario))
        new_id = cur.lastrowid
        conn.commit()
        return jsonify(success=True, id=new_id, msg='Venta extra creada')
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify(success=False, msg=str(e)), 500
    finally:
        try: cur.close()
        except Exception: pass
        try: conn.close()
        except Exception: pass


@app.route('/api/ventas-extras/<int:venta_id>', methods=['PUT'])
@login_required
@role_min_required(9)
def api_ventas_extras_editar(venta_id):
    data = request.get_json(silent=True) or {}
    local = (data.get('local') or '').strip()
    fecha = (data.get('fecha') or '').strip()
    monto_raw = data.get('monto')
    motivo = (data.get('motivo') or '').strip()
    motivo_edicion = (data.get('motivo_edicion') or '').strip()

    if not motivo_edicion:
        return jsonify(success=False, msg='Motivo de edición es obligatorio'), 400
    if not local or not fecha or not motivo:
        return jsonify(success=False, msg='Local, fecha y motivo son obligatorios'), 400
    try:
        monto = float(monto_raw)
    except (TypeError, ValueError):
        return jsonify(success=False, msg='Monto inválido'), 400
    if monto == 0:
        return jsonify(success=False, msg='Monto no puede ser cero'), 400

    usuario = session.get('username', 'sistema')

    conn = get_db_connection()
    cur = conn.cursor(dictionary=True)
    try:
        cur.execute("SELECT id, estado FROM ventas_extras WHERE id=%s", (venta_id,))
        row = cur.fetchone()
        if not row:
            return jsonify(success=False, msg='Registro no encontrado'), 404
        if row['estado'] == 'eliminado':
            return jsonify(success=False, msg='No se puede editar un registro eliminado'), 400

        cur.execute("""
            UPDATE ventas_extras
            SET local=%s, fecha=%s, monto=%s, motivo=%s,
                updated_at=NOW(), updated_by=%s, motivo_edicion=%s
            WHERE id=%s
        """, (local, fecha, monto, motivo, usuario, motivo_edicion, venta_id))
        conn.commit()
        return jsonify(success=True, msg='Venta extra actualizada')
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify(success=False, msg=str(e)), 500
    finally:
        try: cur.close()
        except Exception: pass
        try: conn.close()
        except Exception: pass


@app.route('/api/ventas-extras/<int:venta_id>', methods=['DELETE'])
@login_required
@role_min_required(9)
def api_ventas_extras_eliminar(venta_id):
    data = request.get_json(silent=True) or {}
    motivo_eliminacion = (data.get('motivo_eliminacion') or '').strip()
    if not motivo_eliminacion:
        return jsonify(success=False, msg='Motivo de eliminación es obligatorio'), 400

    usuario = session.get('username', 'sistema')

    conn = get_db_connection()
    cur = conn.cursor(dictionary=True)
    try:
        cur.execute("SELECT id, estado FROM ventas_extras WHERE id=%s", (venta_id,))
        row = cur.fetchone()
        if not row:
            return jsonify(success=False, msg='Registro no encontrado'), 404
        if row['estado'] == 'eliminado':
            return jsonify(success=False, msg='El registro ya está eliminado'), 400

        cur.execute("""
            UPDATE ventas_extras
            SET estado='eliminado', deleted_at=NOW(), deleted_by=%s, motivo_eliminacion=%s
            WHERE id=%s
        """, (usuario, motivo_eliminacion, venta_id))
        conn.commit()
        return jsonify(success=True, msg='Venta extra eliminada')
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify(success=False, msg=str(e)), 500
    finally:
        try: cur.close()
        except Exception: pass
        try: conn.close()
        except Exception: pass


@app.route('/api/ventas-extras/locales', methods=['GET'])
@login_required
@role_min_required(9)
def api_ventas_extras_locales():
    """Devuelve la lista de todos los locales para el dropdown."""
    conn = get_db_connection()
    cur = conn.cursor(dictionary=True)
    try:
        cur.execute("SELECT DISTINCT local FROM locales WHERE local IS NOT NULL AND local != '' ORDER BY local")
        rows = cur.fetchall() or []
        locales = [r['local'] for r in rows if r.get('local')]
        return jsonify(success=True, locales=locales)
    except Exception as e:
        return jsonify(success=False, msg=str(e)), 500
    finally:
        try: cur.close()
        except Exception: pass
        try: conn.close()
        except Exception: pass


@app.route('/api/ventas-extras/reportes-diarios', methods=['POST'])
@login_required
@role_min_required(9)
def api_ventas_extras_reportes_diarios():
    """
    Descarga los 8 reportes diarios de ventas desde el servicio ventas_ng
    y los devuelve empaquetados en un ZIP.

    Body JSON opcional: {"fecha": "YYYY-MM-DD"}  (default: ayer, hora Argentina)
    """
    import io
    import zipfile
    from datetime import date as _date
    from modules.reportes_ventas_ng import obtener_reportes, ReportesVentasError

    data = request.get_json(silent=True) or {}
    fecha_str = (data.get('fecha') or '').strip()
    fecha_obj = None
    if fecha_str:
        try:
            fecha_obj = _date.fromisoformat(fecha_str)
        except ValueError:
            return jsonify(success=False, msg='Fecha inválida, usar YYYY-MM-DD'), 400

    usuario = session.get('username', '?')
    print(f"[REPORTES-VENTAS] Solicitud de '{usuario}' (fecha={fecha_str or 'ayer'})")

    try:
        fecha_rep, archivos = obtener_reportes(fecha=fecha_obj)
    except ReportesVentasError as e:
        print(f"[REPORTES-VENTAS] ❌ Fallo para '{usuario}': {e}")
        return jsonify(success=False, msg=str(e)), 502
    except Exception as e:
        import traceback
        traceback.print_exc()
        print(f"[REPORTES-VENTAS] ❌ Error inesperado para '{usuario}': {e}")
        return jsonify(success=False, msg=f'Error inesperado: {e}'), 500

    print(f"[REPORTES-VENTAS] ✅ {len(archivos)} archivo(s) para '{usuario}' (fecha={fecha_rep})")

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as zf:
        for a in archivos:
            zf.writestr(a['nombre'], a['contenido'])
    buf.seek(0)

    filename = f"reportes_ventas_{fecha_rep}.zip"
    return Response(
        buf.read(),
        mimetype='application/zip',
        headers={'Content-Disposition': f'attachment; filename="{filename}"'}
    )


# =============================================================================
# DUENO_RIBS - Dashboard ejecutivo (Ribs Polo + Ribs Infanta)
# =============================================================================

# Whitelist de sucursales que ve el rol dueno_ribs. Cualquier valor fuera de
# esta lista es rechazado / cae al default (Ribs Polo).
DUENO_RIBS_LOCALES = ['Ribs Polo', 'Ribs Infanta']
DUENO_RIBS_LOCAL_DEFAULT = 'Ribs Polo'


def _dueno_ribs_local_or_default(raw_local):
    """Valida que el local pedido esté en la whitelist. Si no, devuelve el default."""
    if not raw_local:
        return DUENO_RIBS_LOCAL_DEFAULT
    for l in DUENO_RIBS_LOCALES:
        if l.lower() == str(raw_local).strip().lower():
            return l
    return DUENO_RIBS_LOCAL_DEFAULT


@app.route('/dashboard-ribs', endpoint='dashboard_ribs_page')
@login_required
@role_min_required(8)
def dashboard_ribs_page():
    return render_template('dashboard_ribs.html', locales=DUENO_RIBS_LOCALES, local_default=DUENO_RIBS_LOCAL_DEFAULT)


@app.route('/api/dashboard-ribs/locales', methods=['GET'])
@login_required
@role_min_required(8)
def api_dashboard_ribs_locales():
    return jsonify(success=True, locales=DUENO_RIBS_LOCALES, default=DUENO_RIBS_LOCAL_DEFAULT)


@app.route('/api/dashboard-ribs/data', methods=['GET'])
@login_required
@role_min_required(8)
def api_dashboard_ribs_data():
    """
    Retorna los datos del dashboard.
    Query params:
      - local: 'Ribs Polo' | 'Ribs Infanta' (fuera de whitelist -> default 'Ribs Polo')
      - fecha_desde (YYYY-MM-DD) - default: primer día del mes actual
      - fecha_hasta (YYYY-MM-DD) - default: hoy
      - agrupacion: 'dia' (default) | 'semana' | 'mes'
    """
    from datetime import date, timedelta
    from collections import defaultdict

    hoy = date.today()
    ayer = hoy - timedelta(days=1)

    local = _dueno_ribs_local_or_default(request.args.get('local'))

    raw_desde = request.args.get('fecha_desde')
    raw_hasta = request.args.get('fecha_hasta')
    agrupacion = (request.args.get('agrupacion') or 'dia').lower().strip()
    if agrupacion not in ('dia', 'semana', 'mes'):
        agrupacion = 'dia'

    # Default: del 1 del mes actual hasta hoy
    default_desde = hoy.replace(day=1)

    try:
        fecha_desde = datetime.strptime(raw_desde, "%Y-%m-%d").date() if raw_desde else default_desde
    except (ValueError, TypeError):
        fecha_desde = default_desde
    try:
        fecha_hasta = datetime.strptime(raw_hasta, "%Y-%m-%d").date() if raw_hasta else hoy
    except (ValueError, TypeError):
        fecha_hasta = hoy

    if fecha_desde > fecha_hasta:
        return jsonify(success=False, msg="fecha_desde debe ser <= fecha_hasta"), 400
    # Cap 730 dias (2 años) para no matar la DB
    if (fecha_hasta - fecha_desde).days > 730:
        fecha_desde = fecha_hasta - timedelta(days=730)

    conn = get_db_connection()
    cur = conn.cursor(dictionary=True)
    try:
        # 1. Venta de AYER (numero grande)
        cur.execute("""
            SELECT COALESCE(SUM(venta_total_sistema), 0) AS total
            FROM ventas_trns
            WHERE local = %s AND DATE(fecha) = %s
        """, (local,ayer))
        venta_ayer = float((cur.fetchone() or {}).get('total') or 0)

        # 2. Venta del mismo dia de la semana pasada (para comparativo)
        misma_semana_pasada = ayer - timedelta(days=7)
        cur.execute("""
            SELECT COALESCE(SUM(venta_total_sistema), 0) AS total
            FROM ventas_trns
            WHERE local = %s AND DATE(fecha) = %s
        """, (local,misma_semana_pasada))
        venta_semana_pasada = float((cur.fetchone() or {}).get('total') or 0)

        # 3. Comparativo semana actual (últimos 7 días) vs semana anterior (8-14)
        cur.execute("""
            SELECT COALESCE(SUM(venta_total_sistema), 0) AS total
            FROM ventas_trns
            WHERE local = %s AND DATE(fecha) BETWEEN %s AND %s
        """, (local,hoy - timedelta(days=7), hoy - timedelta(days=1)))
        venta_ultimos_7 = float((cur.fetchone() or {}).get('total') or 0)

        cur.execute("""
            SELECT COALESCE(SUM(venta_total_sistema), 0) AS total
            FROM ventas_trns
            WHERE local = %s AND DATE(fecha) BETWEEN %s AND %s
        """, (local,hoy - timedelta(days=14), hoy - timedelta(days=8)))
        venta_7_anteriores = float((cur.fetchone() or {}).get('total') or 0)

        # 4. Serie de ventas del rango elegido (día a día siempre; el agrupado se hace en Python)
        cur.execute("""
            SELECT DATE(fecha) AS fecha, SUM(venta_total_sistema) AS total
            FROM ventas_trns
            WHERE local = %s AND DATE(fecha) BETWEEN %s AND %s
            GROUP BY DATE(fecha)
            ORDER BY DATE(fecha)
        """, (local,fecha_desde, fecha_hasta))
        ventas_por_dia = {}
        for r in cur.fetchall():
            f = r['fecha']
            ventas_por_dia[f] = float(r['total'] or 0)

        # Rellenar días sin ventas
        dias_totales = (fecha_hasta - fecha_desde).days + 1
        serie_dia = []
        for i in range(dias_totales):
            f = fecha_desde + timedelta(days=i)
            serie_dia.append({
                'fecha': f.isoformat(),
                'total': ventas_por_dia.get(f, 0.0),
            })

        # Agrupar según opción
        if agrupacion == 'dia':
            serie_out = serie_dia
        elif agrupacion == 'semana':
            # Semana ISO (lunes-domingo). Etiqueta con inicio de semana.
            grupos = defaultdict(float)
            for item in serie_dia:
                f = datetime.strptime(item['fecha'], '%Y-%m-%d').date()
                inicio_sem = f - timedelta(days=f.weekday())  # lunes
                grupos[inicio_sem.isoformat()] += item['total']
            serie_out = [{'fecha': k, 'total': v} for k, v in sorted(grupos.items())]
        else:  # mes
            grupos = defaultdict(float)
            for item in serie_dia:
                f = datetime.strptime(item['fecha'], '%Y-%m-%d').date()
                clave = f'{f.year:04d}-{f.month:02d}-01'
                grupos[clave] += item['total']
            serie_out = [{'fecha': k, 'total': v} for k, v in sorted(grupos.items())]

        # 5. KPIs del rango (siempre calculados sobre serie_dia)
        totales = [d['total'] for d in serie_dia if d['total'] > 0]
        total_rango = sum(d['total'] for d in serie_dia)
        dias_con_venta = len(totales)
        promedio = (sum(totales) / dias_con_venta) if dias_con_venta > 0 else 0.0
        if totales:
            dia_pico = max(serie_dia, key=lambda x: x['total'])
            dia_valle = min([d for d in serie_dia if d['total'] > 0], key=lambda x: x['total'])
        else:
            dia_pico = None
            dia_valle = None

        return jsonify(
            success=True,
            local=local,
            ayer={
                'fecha': ayer.isoformat(),
                'total': venta_ayer,
            },
            comparativos={
                'venta_semana_pasada_mismo_dia': venta_semana_pasada,
                'delta_vs_semana_pasada_dia': (venta_ayer - venta_semana_pasada),
                'pct_vs_semana_pasada_dia': ((venta_ayer - venta_semana_pasada) / venta_semana_pasada * 100) if venta_semana_pasada > 0 else None,
                'venta_ultimos_7': venta_ultimos_7,
                'venta_7_anteriores': venta_7_anteriores,
                'delta_vs_semana_anterior': (venta_ultimos_7 - venta_7_anteriores),
                'pct_vs_semana_anterior': ((venta_ultimos_7 - venta_7_anteriores) / venta_7_anteriores * 100) if venta_7_anteriores > 0 else None,
            },
            rango={
                'fecha_desde': fecha_desde.isoformat(),
                'fecha_hasta': fecha_hasta.isoformat(),
                'agrupacion': agrupacion,
                'total': total_rango,
                'promedio_dia': promedio,
                'dias_con_venta': dias_con_venta,
                'dias_totales': dias_totales,
                'dia_pico': dia_pico,
                'dia_valle': dia_valle,
            },
            serie=serie_out,
        )
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify(success=False, msg=str(e)), 500
    finally:
        try: cur.close()
        except Exception: pass
        try: conn.close()
        except Exception: pass


@app.route('/api/dashboard-ribs/export', methods=['GET'])
@login_required
@role_min_required(8)
def api_dashboard_ribs_export():
    """
    Exporta a CSV la serie de ventas del rango elegido.
    Query params iguales a /api/dashboard-ribs/data.
    """
    from datetime import date, timedelta
    from io import StringIO
    import csv

    hoy = date.today()
    local = _dueno_ribs_local_or_default(request.args.get('local'))
    raw_desde = request.args.get('fecha_desde')
    raw_hasta = request.args.get('fecha_hasta')

    default_desde = hoy.replace(day=1)

    try:
        fecha_desde = datetime.strptime(raw_desde, "%Y-%m-%d").date() if raw_desde else default_desde
    except (ValueError, TypeError):
        fecha_desde = default_desde
    try:
        fecha_hasta = datetime.strptime(raw_hasta, "%Y-%m-%d").date() if raw_hasta else hoy
    except (ValueError, TypeError):
        fecha_hasta = hoy

    if fecha_desde > fecha_hasta:
        return jsonify(success=False, msg="fecha_desde debe ser <= fecha_hasta"), 400

    conn = get_db_connection()
    cur = conn.cursor(dictionary=True)
    try:
        cur.execute("""
            SELECT DATE(fecha) AS fecha, SUM(venta_total_sistema) AS total
            FROM ventas_trns
            WHERE local = %s AND DATE(fecha) BETWEEN %s AND %s
            GROUP BY DATE(fecha)
            ORDER BY DATE(fecha)
        """, (local, fecha_desde, fecha_hasta))
        rows = cur.fetchall() or []

        buf = StringIO()
        writer = csv.writer(buf)
        writer.writerow(['local', 'fecha', 'venta_total'])
        for r in rows:
            writer.writerow([local, r['fecha'].isoformat(), f"{float(r['total'] or 0):.2f}"])

        csv_data = buf.getvalue()
        buf.close()

        local_slug = local.lower().replace(' ', '_')
        filename = f"{local_slug}_{fecha_desde.isoformat()}_a_{fecha_hasta.isoformat()}.csv"
        return Response(
            csv_data,
            mimetype='text/csv',
            headers={
                'Content-Disposition': f'attachment; filename="{filename}"'
            }
        )
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify(success=False, msg=str(e)), 500
    finally:
        try: cur.close()
        except Exception: pass
        try: conn.close()
        except Exception: pass


# =============================================================================
# REPORTE_BK - Reporte de acreditacion Qantara (terminales BK)
# =============================================================================

def _reporte_bk_rango(req):
    """Parsea y valida fecha_desde/fecha_hasta. Devuelve (desde, hasta, error)."""
    from datetime import date, timedelta
    hoy = date.today()
    raw_desde = req.args.get('fecha_desde')
    raw_hasta = req.args.get('fecha_hasta')
    try:
        fecha_desde = datetime.strptime(raw_desde, "%Y-%m-%d").date() if raw_desde else (hoy - timedelta(days=6))
    except (ValueError, TypeError):
        fecha_desde = hoy - timedelta(days=6)
    try:
        fecha_hasta = datetime.strptime(raw_hasta, "%Y-%m-%d").date() if raw_hasta else hoy
    except (ValueError, TypeError):
        fecha_hasta = hoy
    if fecha_desde > fecha_hasta:
        return None, None, "fecha_desde debe ser <= fecha_hasta"
    if (fecha_hasta - fecha_desde).days > 366:
        fecha_desde = fecha_hasta - timedelta(days=366)
    return fecha_desde, fecha_hasta, None


# Locales que el rol 'gestion_ng' NO ve (el resto de los locales si).
GESTION_NG_LOCALES_EXCLUIDOS = {'Alma Esmeralda', 'Alma Cerrito', 'Tostado', 'Local_Test'}


def _reporte_bk_es_gestion_ng():
    return (session.get('role') or '').lower() == 'gestion_ng'


def _reporte_bk_locales_permitidos(cur):
    """Locales que puede ver el usuario actual. None = sin restriccion (reporte_bk)."""
    if not _reporte_bk_es_gestion_ng():
        return None
    cur.execute("SELECT DISTINCT local FROM locales WHERE local IS NOT NULL AND local <> '' ORDER BY local")
    return [r['local'] for r in cur.fetchall() if r.get('local') and r['local'] not in GESTION_NG_LOCALES_EXCLUIDOS]


def _reporte_bk_locales_param(req):
    """
    Lista de locales pedidos (?local=A&local=B). Vacio = todos.
    Para 'gestion_ng' la lista se recorta SIEMPRE a sus locales permitidos (y si no pide
    ninguno, se devuelven todos los permitidos), asi el filtro queda aplicado en el SQL.
    """
    locales = [l.strip() for l in req.args.getlist('local') if l and l.strip()]
    if not _reporte_bk_es_gestion_ng():
        return locales
    conn = get_db_connection()
    cur = conn.cursor(dictionary=True)
    try:
        permitidos = _reporte_bk_locales_permitidos(cur) or []
    finally:
        try: cur.close()
        except Exception: pass
        try: conn.close()
        except Exception: pass
    if locales:
        return [l for l in locales if l in permitidos] or ['__ninguno__']
    return permitidos or ['__ninguno__']


def _reporte_bk_normalizar_tarjeta(nombre):
    """
    Normaliza el nombre de la tarjeta para agrupar sin duplicar por acentos/espacios.
    Ej: 'VISA DÉBITO' y 'VISA DEBITO' -> 'VISA DEBITO'.
    """
    import unicodedata
    if not nombre:
        return ''
    s = str(nombre).strip().upper()
    s = ''.join(c for c in unicodedata.normalize('NFD', s) if unicodedata.category(c) != 'Mn')
    s = ' '.join(s.split())  # colapsar espacios múltiples
    return s


@app.route('/reporte-bk', endpoint='reporte_bk_page')
@login_required
@role_min_required(8)
def reporte_bk_page():
    return render_template('reporte_bk.html', es_gestion_ng=_reporte_bk_es_gestion_ng(),
                           puede_anticipos=_puede_exportar_anticipos())


@app.route('/api/reporte-bk/locales', methods=['GET'])
@login_required
@role_min_required(8)
def api_reporte_bk_locales():
    """Locales para el selector de filtros. gestion_ng: solo sus locales permitidos."""
    conn = get_db_connection()
    cur = conn.cursor(dictionary=True)
    try:
        permitidos = _reporte_bk_locales_permitidos(cur)
        if permitidos is not None:
            return jsonify(success=True, locales=permitidos)
        cur.execute("SELECT DISTINCT local FROM tarjetas_trns WHERE local IS NOT NULL AND local <> '' ORDER BY local")
        locales = [r['local'] for r in cur.fetchall() if r.get('local')]
        return jsonify(success=True, locales=locales)
    except Exception as e:
        return jsonify(success=False, msg=str(e)), 500
    finally:
        try: cur.close()
        except Exception: pass
        try: conn.close()
        except Exception: pass


@app.route('/api/reporte-bk/data', methods=['GET'])
@login_required
@role_min_required(8)
def api_reporte_bk_data():
    """
    Reporte Qantara: un bloque por local con movimiento en terminales BK.
    Solo terminales bk=1. monto + monto_tip se suman como uno.
    Comision = Bruto * 0.05 ; Neto = Bruto - Comision.
    """
    from datetime import timedelta
    from collections import defaultdict

    COMISION_PCT = 0.05

    fecha_desde, fecha_hasta, err = _reporte_bk_rango(request)
    if err:
        return jsonify(success=False, msg=err), 400
    locales_filtro = _reporte_bk_locales_param(request)

    conn = get_db_connection()
    cur = conn.cursor(dictionary=True)
    try:
        sql = """
            SELECT t.local,
                   DATE(t.fecha) AS fecha,
                   UPPER(TRIM(t.tarjeta)) AS tarjeta,
                   SUM(t.monto + COALESCE(t.monto_tip, 0)) AS bruto
            FROM tarjetas_trns t
            JOIN terminales tm
                ON tm.local = t.local AND tm.terminal = t.terminal
            WHERE tm.bk = 1
              AND DATE(t.fecha) BETWEEN %s AND %s
        """
        params = [fecha_desde, fecha_hasta]
        if locales_filtro:
            placeholders = ','.join(['%s'] * len(locales_filtro))
            sql += " AND t.local IN (" + placeholders + ")"
            params.extend(locales_filtro)
        sql += " GROUP BY t.local, DATE(t.fecha), UPPER(TRIM(t.tarjeta))"

        cur.execute(sql, tuple(params))
        rows = cur.fetchall() or []

        dias = (fecha_hasta - fecha_desde).days + 1
        dates = [(fecha_desde + timedelta(days=i)).isoformat() for i in range(dias)]

        data = defaultdict(lambda: defaultdict(lambda: defaultdict(float)))
        for r in rows:
            local = r['local']
            fecha_s = r['fecha'].isoformat()
            # Normalizar acentos/espacios para no duplicar 'VISA DÉBITO' vs 'VISA DEBITO'
            tarjeta = _reporte_bk_normalizar_tarjeta(r['tarjeta'])
            bruto = float(r['bruto'] or 0)
            concepto = 'QR' if tarjeta == 'PAGOS INMEDIATOS' else tarjeta
            data[local][concepto][fecha_s] += bruto

        # Acumulador para el reporte GENERAL (todos los locales sumados por concepto/fecha)
        general = defaultdict(lambda: defaultdict(float))

        def _armar_bloque(local_nombre, conceptos):
            """Devuelve un bloque {local, filas, total} o None si no hay movimiento."""
            filas = []
            for concepto, por_fecha in conceptos.items():
                bruto_total = sum(por_fecha.values())
                if bruto_total <= 0:
                    continue
                comision = round(bruto_total * COMISION_PCT, 2)
                neto = round(bruto_total - comision, 2)
                filas.append({
                    'concepto': concepto,
                    'por_fecha': {d: round(por_fecha.get(d, 0.0), 2) for d in dates},
                    'bruto': round(bruto_total, 2),
                    'comision': comision,
                    'neto': neto,
                })
            if not filas:
                return None
            filas.sort(key=lambda x: x['bruto'], reverse=True)
            bruto_local = round(sum(f['bruto'] for f in filas), 2)
            comision_local = round(bruto_local * COMISION_PCT, 2)
            neto_local = round(bruto_local - comision_local, 2)
            total_por_fecha = {d: round(sum(f['por_fecha'].get(d, 0.0) for f in filas), 2) for d in dates}
            return {
                'local': local_nombre,
                'filas': filas,
                'total': {
                    'por_fecha': total_por_fecha,
                    'bruto': bruto_local,
                    'comision': comision_local,
                    'neto': neto_local,
                },
            }

        reporte = []
        for local in sorted(data.keys()):
            conceptos = data[local]
            # Acumular en el general
            for concepto, por_fecha in conceptos.items():
                for d, v in por_fecha.items():
                    general[concepto][d] += v
            bloque = _armar_bloque(local, conceptos)
            if bloque:
                reporte.append(bloque)

        # Bloque GENERAL (todos los locales seleccionados sumados)
        bloque_general = _armar_bloque('GENERAL (todos los locales)', general) if general else None

        return jsonify(
            success=True,
            fecha_desde=fecha_desde.isoformat(),
            fecha_hasta=fecha_hasta.isoformat(),
            dates=dates,
            comision_pct=COMISION_PCT,
            general=bloque_general,
            reporte=reporte,
        )
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify(success=False, msg=str(e)), 500
    finally:
        try: cur.close()
        except Exception: pass
        try: conn.close()
        except Exception: pass


@app.route('/api/reporte-bk/export', methods=['GET'])
@login_required
@role_min_required(8)
def api_reporte_bk_export():
    """
    Excel crudo de TODOS los medios de cobro (todos los locales/terminales,
    no solo BK) del rango + locales elegidos. Una fila por medio, con columnas
    TIPO (TARJETA / QR / EFECTIVO / MP / RAPPI / PEDIDOSYA / CTA CTE / PROPINA)
    y DESCRIPCION (VISA, Pagos Inmediatos, Nro de remesa, etc.). Las propinas
    de tarjetas y MP se desglosan como filas TIPO=PROPINA. Para verificar
    contra la BD.
    """
    from io import BytesIO
    from unicodedata import normalize as _unormalize, combining as _ucombining
    import openpyxl
    from openpyxl.styles import Font, PatternFill, Alignment

    fecha_desde, fecha_hasta, err = _reporte_bk_rango(request)
    if err:
        return jsonify(success=False, msg=err), 400
    locales_filtro = _reporte_bk_locales_param(request)

    def _norm_txt(s):
        s = (s or '').strip()
        s = ''.join(c for c in _unormalize('NFD', s) if not _ucombining(c))
        return ' '.join(s.upper().split())

    def _filtro_local(sql, params, col='local'):
        if locales_filtro:
            ph = ','.join(['%s'] * len(locales_filtro))
            sql += " AND " + col + " IN (" + ph + ")"
            params.extend(locales_filtro)
        return sql

    conn = get_db_connection()
    cur = conn.cursor(dictionary=True)
    try:
        # filas = [local, fecha(date), terminal, tipo, descripcion, es_bk(0/1), monto(float)]
        filas = []

        # ── TARJETAS + QR (con propina desglosada) ──
        sql = """
            SELECT t.local,
                   DATE(t.fecha) AS fecha,
                   t.terminal,
                   UPPER(TRIM(t.tarjeta)) AS tarjeta,
                   COALESCE(MAX(tm.bk), 0) AS es_bk,
                   SUM(t.monto) AS monto,
                   SUM(COALESCE(t.monto_tip, 0)) AS propina
            FROM tarjetas_trns t
            LEFT JOIN terminales tm
                ON tm.local = t.local AND tm.terminal = t.terminal
            WHERE DATE(t.fecha) BETWEEN %s AND %s
        """
        params = [fecha_desde, fecha_hasta]
        sql = _filtro_local(sql, params, 't.local')
        sql += " GROUP BY t.local, DATE(t.fecha), t.terminal, UPPER(TRIM(t.tarjeta))"
        cur.execute(sql, tuple(params))
        for r in cur.fetchall() or []:
            tarj = _norm_txt(r['tarjeta'])
            es_bk = int(r['es_bk'] or 0)
            es_qr = (tarj == 'PAGOS INMEDIATOS')
            tipo = 'QR' if es_qr else 'TARJETA'
            desc = 'Pagos Inmediatos' if es_qr else (tarj or '(sin tipo)')
            monto = float(r['monto'] or 0)
            propina = float(r['propina'] or 0)
            if monto != 0:
                filas.append([r['local'], r['fecha'], r['terminal'] or '', tipo, desc, es_bk, monto])
            if propina != 0:
                filas.append([r['local'], r['fecha'], r['terminal'] or '', 'PROPINA',
                              ('QR - ' + desc) if es_qr else ('Tarjeta - ' + desc), es_bk, propina])

        # ── EFECTIVO (remesas) ── incluye remesas espejo de anticipos (marcadas).
        # Para remesas USD el importe real esta en total_conversion (USD * cotizacion),
        # no en monto (que suele venir 0). Convertimos a ARS y aclaramos el detalle USD.
        sql = """
            SELECT local, DATE(fecha) AS fecha, nro_remesa, origen_anticipo_id,
                   UPPER(COALESCE(divisa, 'ARS')) AS divisa,
                   monto, monto_usd, cotizacion_divisa,
                   CASE
                       WHEN UPPER(COALESCE(divisa, 'ARS')) = 'USD'
                           THEN COALESCE(NULLIF(total_conversion, 0), monto_usd * cotizacion_divisa, 0)
                       ELSE monto
                   END AS monto_ars
            FROM remesas_trns
            WHERE DATE(fecha) BETWEEN %s AND %s
        """
        params = [fecha_desde, fecha_hasta]
        sql = _filtro_local(sql, params, 'local')
        cur.execute(sql, tuple(params))
        for r in cur.fetchall() or []:
            monto = float(r['monto_ars'] or 0)
            if monto == 0:
                continue
            nro = (r['nro_remesa'] or '').strip() or 's/nro'
            es_ant = r['origen_anticipo_id'] is not None
            desc = ('Anticipo - Remesa ' + nro) if es_ant else ('Remesa ' + nro)
            if r['divisa'] == 'USD':
                usd = float(r['monto_usd'] or 0)
                cot = float(r['cotizacion_divisa'] or 0)
                desc += f" (USD {usd:,.2f} @ {cot:,.2f})"
            filas.append([r['local'], r['fecha'], '', 'EFECTIVO', desc, 0, monto])

        # ── MERCADOPAGO ── NORMAL=MP, TIP=PROPINA
        sql = """
            SELECT local, DATE(fecha) AS fecha, terminal, UPPER(TRIM(tipo)) AS tipo,
                   SUM(importe) AS monto
            FROM mercadopago_trns
            WHERE DATE(fecha) BETWEEN %s AND %s
        """
        params = [fecha_desde, fecha_hasta]
        sql = _filtro_local(sql, params, 'local')
        sql += " GROUP BY local, DATE(fecha), terminal, UPPER(TRIM(tipo))"
        cur.execute(sql, tuple(params))
        for r in cur.fetchall() or []:
            monto = float(r['monto'] or 0)
            if monto == 0:
                continue
            es_tip = (r['tipo'] == 'TIP')
            if es_tip:
                filas.append([r['local'], r['fecha'], r['terminal'] or '', 'PROPINA', 'MercadoPago', 0, monto])
            else:
                filas.append([r['local'], r['fecha'], r['terminal'] or '', 'MP', 'MercadoPago', 0, monto])

        # ── RAPPI ──
        sql = "SELECT local, DATE(fecha) AS fecha, SUM(monto) AS monto FROM rappi_trns WHERE DATE(fecha) BETWEEN %s AND %s"
        params = [fecha_desde, fecha_hasta]
        sql = _filtro_local(sql, params, 'local')
        sql += " GROUP BY local, DATE(fecha)"
        cur.execute(sql, tuple(params))
        for r in cur.fetchall() or []:
            monto = float(r['monto'] or 0)
            if monto != 0:
                filas.append([r['local'], r['fecha'], '', 'RAPPI', 'Rappi', 0, monto])

        # ── PEDIDOSYA ──
        sql = "SELECT local, DATE(fecha) AS fecha, SUM(monto) AS monto FROM pedidosya_trns WHERE DATE(fecha) BETWEEN %s AND %s"
        params = [fecha_desde, fecha_hasta]
        sql = _filtro_local(sql, params, 'local')
        sql += " GROUP BY local, DATE(fecha)"
        cur.execute(sql, tuple(params))
        for r in cur.fetchall() or []:
            monto = float(r['monto'] or 0)
            if monto != 0:
                filas.append([r['local'], r['fecha'], '', 'PEDIDOSYA', 'PedidosYa', 0, monto])

        # ── CUENTAS CORRIENTES ──
        sql = """
            SELECT local, DATE(fecha) AS fecha,
                   COALESCE(NULLIF(TRIM(comentario), ''), CONCAT('Cliente ', COALESCE(cliente_id,''))) AS descripcion,
                   SUM(monto) AS monto
            FROM cuentas_corrientes_trns
            WHERE DATE(fecha) BETWEEN %s AND %s
              AND COALESCE(estado, 'ok') <> 'eliminado'
        """
        params = [fecha_desde, fecha_hasta]
        sql = _filtro_local(sql, params, 'local')
        sql += " GROUP BY local, DATE(fecha), descripcion"
        cur.execute(sql, tuple(params))
        for r in cur.fetchall() or []:
            monto = float(r['monto'] or 0)
            if monto != 0:
                filas.append([r['local'], r['fecha'], '', 'CTA CTE', (r['descripcion'] or 'Cuenta corriente'), 0, monto])

        # Orden: local, fecha, tipo, descripcion
        filas.sort(key=lambda x: (str(x[0]), x[1].isoformat(), str(x[3]), str(x[4])))

        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Medios de cobro"
        headers = ["Local", "Fecha", "Terminal", "Tipo", "Descripcion", "Es BK", "Monto"]
        ws.append(headers)
        hfont = Font(bold=True, color="FFFFFF")
        hfill = PatternFill(start_color="1F4E78", end_color="1F4E78", fill_type="solid")
        for ci in range(1, len(headers) + 1):
            c = ws.cell(row=1, column=ci)
            c.font = hfont
            c.fill = hfill
            c.alignment = Alignment(horizontal='center')

        for f in filas:
            ws.append([
                f[0],
                f[1].isoformat(),
                f[2] or '',
                f[3],
                f[4],
                'SI' if int(f[5] or 0) == 1 else 'NO',
                float(f[6] or 0),
            ])

        for col in ws.columns:
            max_len = max((len(str(c.value or "")) for c in col), default=10)
            ws.column_dimensions[col[0].column_letter].width = min(max_len + 3, 45)

        bio = BytesIO()
        wb.save(bio)
        bio.seek(0)
        filename = "medios_cobro_" + fecha_desde.isoformat() + "_a_" + fecha_hasta.isoformat() + ".xlsx"
        return Response(
            bio.read(),
            mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            headers={'Content-Disposition': 'attachment; filename="' + filename + '"'}
        )
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify(success=False, msg=str(e)), 500
    finally:
        try: cur.close()
        except Exception: pass
        try: conn.close()
        except Exception: pass


@app.route('/api/reporte-bk/export-ventas', methods=['GET'])
@login_required
@role_min_required(8)
def api_reporte_bk_export_ventas():
    """
    Excel de las ventas declaradas, leidas directo de la tabla ventas_trns
    (columna venta_total_sistema), agrupadas por local + fecha, para el rango
    + locales elegidos. Todos los locales (no solo BK). Excluye eliminadas.
    """
    from io import BytesIO
    import openpyxl
    from openpyxl.styles import Font, PatternFill, Alignment

    fecha_desde, fecha_hasta, err = _reporte_bk_rango(request)
    if err:
        return jsonify(success=False, msg=err), 400
    locales_filtro = _reporte_bk_locales_param(request)

    conn = get_db_connection()
    cur = conn.cursor(dictionary=True)
    try:
        sql = """
            SELECT local,
                   DATE(fecha) AS fecha,
                   SUM(venta_total_sistema) AS venta_total
            FROM ventas_trns
            WHERE DATE(fecha) BETWEEN %s AND %s
              AND estado <> 'eliminado'
        """
        params = [fecha_desde, fecha_hasta]
        if locales_filtro:
            ph = ','.join(['%s'] * len(locales_filtro))
            sql += " AND local IN (" + ph + ")"
            params.extend(locales_filtro)
        sql += " GROUP BY local, DATE(fecha) ORDER BY local, DATE(fecha)"

        cur.execute(sql, tuple(params))
        rows = cur.fetchall() or []

        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Ventas"
        headers = ["Local", "Fecha", "Venta Total"]
        ws.append(headers)
        hfont = Font(bold=True, color="FFFFFF")
        hfill = PatternFill(start_color="1F4E78", end_color="1F4E78", fill_type="solid")
        for ci in range(1, len(headers) + 1):
            c = ws.cell(row=1, column=ci)
            c.font = hfont
            c.fill = hfill
            c.alignment = Alignment(horizontal='center')

        total_general = 0.0
        for r in rows:
            venta = float(r['venta_total'] or 0)
            total_general += venta
            ws.append([
                r['local'],
                r['fecha'].isoformat(),
                venta,
            ])

        # Fila de total general
        if rows:
            ws.append(["TOTAL", "", round(total_general, 2)])
            last = ws.max_row
            for ci in range(1, len(headers) + 1):
                ws.cell(row=last, column=ci).font = Font(bold=True)

        for col in ws.columns:
            max_len = max((len(str(c.value or "")) for c in col), default=10)
            ws.column_dimensions[col[0].column_letter].width = min(max_len + 3, 45)

        bio = BytesIO()
        wb.save(bio)
        bio.seek(0)
        filename = "ventas_" + fecha_desde.isoformat() + "_a_" + fecha_hasta.isoformat() + ".xlsx"
        return Response(
            bio.read(),
            mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            headers={'Content-Disposition': 'attachment; filename="' + filename + '"'}
        )
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify(success=False, msg=str(e)), 500
    finally:
        try: cur.close()
        except Exception: pass
        try: conn.close()
        except Exception: pass


@app.route('/api/reporte-bk/export-facturas', methods=['GET'])
@login_required
@role_min_required(8)
def api_reporte_bk_export_facturas():
    """
    Excel de facturas del rango + locales elegidos, una fila por comprobante:
    hoja "Facturas" (facturas_trns: Z/A/B/CC viejas) y hoja "Cuentas Corrientes"
    (cuentas_corrientes_trns con el cliente). Excluye eliminadas.
    """
    from io import BytesIO
    import openpyxl
    from openpyxl.styles import Font, PatternFill, Alignment

    fecha_desde, fecha_hasta, err = _reporte_bk_rango(request)
    if err:
        return jsonify(success=False, msg=err), 400
    locales_filtro = _reporte_bk_locales_param(request)

    def _filtro_local(sql, params, col):
        if locales_filtro:
            ph = ','.join(['%s'] * len(locales_filtro))
            sql += " AND " + col + " IN (" + ph + ")"
            params.extend(locales_filtro)
        return sql

    def _hoja(ws, headers, filas, col_monto):
        ws.append(headers)
        hfont = Font(bold=True, color="FFFFFF")
        hfill = PatternFill(start_color="1F4E78", end_color="1F4E78", fill_type="solid")
        for ci in range(1, len(headers) + 1):
            c = ws.cell(row=1, column=ci)
            c.font = hfont; c.fill = hfill; c.alignment = Alignment(horizontal='center')
        total = 0.0
        for f in filas:
            ws.append(f)
            total += float(f[col_monto] or 0)
        if filas:
            fila_total = [""] * len(headers)
            fila_total[0] = "TOTAL"
            fila_total[col_monto] = round(total, 2)
            ws.append(fila_total)
            for ci in range(1, len(headers) + 1):
                ws.cell(row=ws.max_row, column=ci).font = Font(bold=True)
        for col in ws.columns:
            max_len = max((len(str(c.value or "")) for c in col), default=10)
            ws.column_dimensions[col[0].column_letter].width = min(max_len + 3, 45)

    conn = get_db_connection()
    cur = conn.cursor(dictionary=True)
    try:
        sql = """
            SELECT f.local, DATE(f.fecha) AS fecha, f.caja, f.turno, f.tipo, f.punto_venta, f.nro_factura,
                   f.monto, f.estado, f.sernr_oppen, f.comentario
            FROM facturas_trns f
            WHERE DATE(f.fecha) BETWEEN %s AND %s
              AND COALESCE(f.estado, 'ok') <> 'eliminado'
        """
        params = [fecha_desde, fecha_hasta]
        sql = _filtro_local(sql, params, 'f.local')
        sql += " ORDER BY f.local, DATE(f.fecha), f.caja, f.turno, f.tipo, f.punto_venta, f.nro_factura"
        cur.execute(sql, tuple(params))
        facturas = [[r['local'], r['fecha'].isoformat(), r['caja'], r['turno'], r['tipo'], r['punto_venta'], r['nro_factura'],
                     float(r['monto'] or 0), r['estado'], r['sernr_oppen'], r['comentario'] or ''] for r in cur.fetchall() or []]

        sql = """
            SELECT cc.local, DATE(cc.fecha) AS fecha, cc.caja, cc.turno, cli.nombre_cliente, cli.codigo_oppen,
                   cc.punto_venta, cc.nro_comanda, cc.monto, cc.estado, cc.sernr_oppen
            FROM cuentas_corrientes_trns cc
            LEFT JOIN clientes_cta_cte cli ON cli.id = cc.cliente_id
            WHERE DATE(cc.fecha) BETWEEN %s AND %s
              AND COALESCE(cc.estado, 'ok') <> 'eliminado'
        """
        params = [fecha_desde, fecha_hasta]
        sql = _filtro_local(sql, params, 'cc.local')
        sql += " ORDER BY cc.local, DATE(cc.fecha), cc.caja, cc.turno, cli.nombre_cliente"
        cur.execute(sql, tuple(params))
        ctas = [[r['local'], r['fecha'].isoformat(), r['caja'], r['turno'], r['nombre_cliente'] or '', r['codigo_oppen'] or '',
                 r['punto_venta'] or '', r['nro_comanda'] or '', float(r['monto'] or 0), r['estado'], r['sernr_oppen']] for r in cur.fetchall() or []]

        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Facturas"
        _hoja(ws, ["Local", "Fecha", "Caja", "Turno", "Tipo", "Punto de venta", "N° factura", "Monto", "Estado", "SerNr Oppen", "Comentario"], facturas, 7)
        ws2 = wb.create_sheet("Cuentas Corrientes")
        _hoja(ws2, ["Local", "Fecha", "Caja", "Turno", "Cliente", "Código Oppen", "Punto de venta", "N° comanda", "Monto", "Estado", "SerNr Oppen"], ctas, 8)

        bio = BytesIO()
        wb.save(bio)
        bio.seek(0)
        filename = "facturas_" + fecha_desde.isoformat() + "_a_" + fecha_hasta.isoformat() + ".xlsx"
        return Response(
            bio.read(),
            mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            headers={'Content-Disposition': 'attachment; filename="' + filename + '"'}
        )
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify(success=False, msg=str(e)), 500
    finally:
        try: cur.close()
        except Exception: pass
        try: conn.close()
        except Exception: pass


@app.route('/api/reporte-bk/export-venta-fiscal', methods=['GET'])
@login_required
@role_min_required(8)
def api_reporte_bk_export_venta_fiscal():
    """
    Excel de la venta fiscal (facturas A, B y Z) de los locales elegidos en el rango:
    fecha, local, monto, tipo y N de factura, una fila por comprobante, fecha descendente.
    Solo para el rol reporte_bk (y soporte). Excluye comprobantes eliminados.
    """
    from io import BytesIO
    import openpyxl
    from openpyxl.styles import Font, PatternFill, Alignment

    if (session.get('role') or '').lower() != 'reporte_bk' and get_user_level() < 10:
        return jsonify(success=False, msg='Este reporte es solo para el usuario de reporte BK'), 403

    fecha_desde, fecha_hasta, err = _reporte_bk_rango(request)
    if err:
        return jsonify(success=False, msg=err), 400
    locales_filtro = _reporte_bk_locales_param(request)

    conn = get_db_connection()
    cur = conn.cursor(dictionary=True)
    try:
        sql = """
            SELECT f.fecha, f.local, f.monto, f.tipo, f.nro_factura
            FROM facturas_trns f
            WHERE f.tipo IN ('A', 'B', 'Z')
              AND DATE(f.fecha) BETWEEN %s AND %s
              AND COALESCE(f.estado, 'ok') <> 'eliminado'
        """
        params = [fecha_desde, fecha_hasta]
        if locales_filtro:
            ph = ','.join(['%s'] * len(locales_filtro))
            sql += " AND f.local IN (" + ph + ")"
            params.extend(locales_filtro)
        sql += " ORDER BY f.fecha DESC, f.local, f.tipo, f.nro_factura"
        cur.execute(sql, tuple(params))
        rows = cur.fetchall() or []

        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Venta fiscal"
        headers = ["Fecha", "Local", "Monto", "Tipo", "N° factura"]
        ws.append(headers)
        hfont = Font(bold=True, color="FFFFFF")
        hfill = PatternFill(start_color="1F4E78", end_color="1F4E78", fill_type="solid")
        for ci in range(1, len(headers) + 1):
            c = ws.cell(row=1, column=ci)
            c.font = hfont; c.fill = hfill; c.alignment = Alignment(horizontal='center')
        for r in rows:
            f = r['fecha']
            f = f.date() if hasattr(f, 'date') else f
            ws.append([f, r['local'], float(r['monto'] or 0), r['tipo'], r['nro_factura']])
            ws.cell(row=ws.max_row, column=1).number_format = 'DD/MM/YYYY'
            ws.cell(row=ws.max_row, column=3).number_format = '#,##0.00'
        ws.freeze_panes = 'A2'
        ws.auto_filter.ref = ws.dimensions
        for col in ws.columns:
            max_len = max((len(str(c.value or "")) for c in col), default=10)
            ws.column_dimensions[col[0].column_letter].width = min(max_len + 3, 45)

        bio = BytesIO()
        wb.save(bio)
        bio.seek(0)
        filename = "venta_fiscal_" + fecha_desde.isoformat() + "_a_" + fecha_hasta.isoformat() + ".xlsx"
        return Response(
            bio.read(),
            mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            headers={'Content-Disposition': 'attachment; filename="' + filename + '"'}
        )
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify(success=False, msg=str(e)), 500
    finally:
        try: cur.close()
        except Exception: pass
        try: conn.close()
        except Exception: pass


# =============================================================================
# REPORTE_FABRIC - Reporte exclusivo del gerente de Fabric Sushi
# =============================================================================
# El local esta HARDCODEADO a 'Fabric Sushi' en el backend. Nunca se toma de un
# parametro del usuario, para que este rol no pueda ver ningun otro local.

REPORTE_FABRIC_LOCAL = 'Fabric Sushi'


def _reporte_fabric_rango(req):
    """Parsea fecha_desde/fecha_hasta. Default: ultimos 30 dias."""
    from datetime import date, timedelta
    hoy = date.today()
    raw_desde = req.args.get('fecha_desde')
    raw_hasta = req.args.get('fecha_hasta')
    try:
        fecha_desde = datetime.strptime(raw_desde, "%Y-%m-%d").date() if raw_desde else (hoy - timedelta(days=29))
    except (ValueError, TypeError):
        fecha_desde = hoy - timedelta(days=29)
    try:
        fecha_hasta = datetime.strptime(raw_hasta, "%Y-%m-%d").date() if raw_hasta else hoy
    except (ValueError, TypeError):
        fecha_hasta = hoy
    if fecha_desde > fecha_hasta:
        return None, None, "fecha_desde debe ser <= fecha_hasta"
    if (fecha_hasta - fecha_desde).days > 800:
        fecha_desde = fecha_hasta - timedelta(days=800)
    return fecha_desde, fecha_hasta, None


@app.route('/reporte-fabric', endpoint='reporte_fabric_page')
@login_required
@role_min_required(8)
def reporte_fabric_page():
    return render_template('reporte_fabric.html', local=REPORTE_FABRIC_LOCAL)


@app.route('/api/reporte-fabric/data', methods=['GET'])
@login_required
@role_min_required(8)
def api_reporte_fabric_data():
    """
    Venta de Fabric Sushi (ventas_trns) agrupada por dia / semana / mes.
    ?agrupar=dia|semana|mes  (default: dia)
    """
    fecha_desde, fecha_hasta, err = _reporte_fabric_rango(request)
    if err:
        return jsonify(success=False, msg=err), 400

    agrupar = (request.args.get('agrupar') or 'dia').strip().lower()
    if agrupar not in ('dia', 'semana', 'mes'):
        agrupar = 'dia'

    if agrupar == 'semana':
        # Lunes de la semana ISO como etiqueta del periodo
        periodo_sql = "DATE_SUB(DATE(fecha), INTERVAL WEEKDAY(fecha) DAY)"
    elif agrupar == 'mes':
        periodo_sql = "DATE_FORMAT(fecha, '%Y-%m-01')"
    else:
        periodo_sql = "DATE(fecha)"

    conn = get_db_connection()
    cur = conn.cursor(dictionary=True)
    try:
        sql = f"""
            SELECT {periodo_sql} AS periodo,
                   SUM(venta_total_sistema) AS venta_total,
                   COUNT(*) AS cargas
            FROM ventas_trns
            WHERE local = %s
              AND DATE(fecha) BETWEEN %s AND %s
              AND estado <> 'eliminado'
            GROUP BY periodo
            ORDER BY periodo
        """
        cur.execute(sql, (REPORTE_FABRIC_LOCAL, fecha_desde, fecha_hasta))
        rows = cur.fetchall() or []

        filas = []
        total = 0.0
        for r in rows:
            v = float(r['venta_total'] or 0)
            total += v
            per = r['periodo']
            per_s = per.isoformat() if hasattr(per, 'isoformat') else str(per)
            filas.append({'periodo': per_s, 'venta_total': round(v, 2), 'cargas': int(r['cargas'] or 0)})

        return jsonify(
            success=True,
            local=REPORTE_FABRIC_LOCAL,
            agrupar=agrupar,
            fecha_desde=fecha_desde.isoformat(),
            fecha_hasta=fecha_hasta.isoformat(),
            filas=filas,
            total=round(total, 2),
        )
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify(success=False, msg=str(e)), 500
    finally:
        try: cur.close()
        except Exception: pass
        try: conn.close()
        except Exception: pass


@app.route('/api/reporte-fabric/export', methods=['GET'])
@login_required
@role_min_required(8)
def api_reporte_fabric_export():
    """
    Excel de Fabric Sushi con 3 hojas: Ventas (por dia), Medios de cobro
    (detalle) y Gastos (detalle por gasto). Rango de fechas del filtro.
    Local siempre 'Fabric Sushi'.
    """
    from io import BytesIO
    import openpyxl
    from openpyxl.styles import Font, PatternFill, Alignment

    fecha_desde, fecha_hasta, err = _reporte_fabric_rango(request)
    if err:
        return jsonify(success=False, msg=err), 400

    local = REPORTE_FABRIC_LOCAL
    conn = get_db_connection()
    cur = conn.cursor(dictionary=True)

    hfont = Font(bold=True, color="FFFFFF")
    hfill = PatternFill(start_color="1F4E78", end_color="1F4E78", fill_type="solid")

    def _header(ws, headers):
        ws.append(headers)
        for ci in range(1, len(headers) + 1):
            c = ws.cell(row=1, column=ci)
            c.font = hfont
            c.fill = hfill
            c.alignment = Alignment(horizontal='center')

    def _autosize(ws):
        for col in ws.columns:
            max_len = max((len(str(c.value or "")) for c in col), default=10)
            ws.column_dimensions[col[0].column_letter].width = min(max_len + 3, 45)

    try:
        wb = openpyxl.Workbook()

        # ── Hoja 1: Ventas (por dia) ──
        ws = wb.active
        ws.title = "Ventas"
        _header(ws, ["Fecha", "Venta Total", "Cargas"])
        cur.execute("""
            SELECT DATE(fecha) AS fecha, SUM(venta_total_sistema) AS venta, COUNT(*) AS cargas
            FROM ventas_trns
            WHERE local = %s AND DATE(fecha) BETWEEN %s AND %s AND estado <> 'eliminado'
            GROUP BY DATE(fecha) ORDER BY DATE(fecha)
        """, (local, fecha_desde, fecha_hasta))
        tot_v = 0.0
        for r in cur.fetchall() or []:
            v = float(r['venta'] or 0); tot_v += v
            ws.append([r['fecha'].isoformat(), v, int(r['cargas'] or 0)])
        ws.append(["TOTAL", round(tot_v, 2), ""])
        ws.cell(row=ws.max_row, column=1).font = Font(bold=True)
        ws.cell(row=ws.max_row, column=2).font = Font(bold=True)
        _autosize(ws)

        # ── Hoja 2: Medios de cobro (detalle) ──
        ws2 = wb.create_sheet("Medios de cobro")
        _header(ws2, ["Fecha", "Tipo", "Descripcion", "Monto"])
        medios = []

        # Tarjetas (monto + propina en la misma fila descriptiva)
        cur.execute("""
            SELECT DATE(fecha) AS fecha, UPPER(TRIM(tarjeta)) AS tarjeta, terminal,
                   SUM(monto) AS monto, SUM(COALESCE(monto_tip,0)) AS propina
            FROM tarjetas_trns
            WHERE local = %s AND DATE(fecha) BETWEEN %s AND %s
            GROUP BY DATE(fecha), UPPER(TRIM(tarjeta)), terminal
        """, (local, fecha_desde, fecha_hasta))
        for r in cur.fetchall() or []:
            tarj = (r['tarjeta'] or '').strip()
            es_qr = (tarj == 'PAGOS INMEDIATOS')
            tipo = 'QR' if es_qr else 'TARJETA'
            desc = 'Pagos Inmediatos' if es_qr else (tarj or '(sin tipo)')
            m = float(r['monto'] or 0); p = float(r['propina'] or 0)
            if m != 0:
                medios.append([r['fecha'], tipo, desc, m])
            if p != 0:
                medios.append([r['fecha'], 'PROPINA', ('QR - ' + desc) if es_qr else ('Tarjeta - ' + desc), p])

        # Efectivo (remesas, USD convertido a ARS)
        cur.execute("""
            SELECT DATE(fecha) AS fecha, nro_remesa, origen_anticipo_id,
                   UPPER(COALESCE(divisa,'ARS')) AS divisa, monto, monto_usd, cotizacion_divisa,
                   CASE WHEN UPPER(COALESCE(divisa,'ARS'))='USD'
                        THEN COALESCE(NULLIF(total_conversion,0), monto_usd*cotizacion_divisa, 0)
                        ELSE monto END AS monto_ars
            FROM remesas_trns
            WHERE local = %s AND DATE(fecha) BETWEEN %s AND %s
        """, (local, fecha_desde, fecha_hasta))
        for r in cur.fetchall() or []:
            m = float(r['monto_ars'] or 0)
            if m == 0:
                continue
            nro = (r['nro_remesa'] or '').strip() or 's/nro'
            desc = ('Anticipo - Remesa ' + nro) if r['origen_anticipo_id'] is not None else ('Remesa ' + nro)
            if r['divisa'] == 'USD':
                desc += f" (USD {float(r['monto_usd'] or 0):,.2f} @ {float(r['cotizacion_divisa'] or 0):,.2f})"
            medios.append([r['fecha'], 'EFECTIVO', desc, m])

        # MercadoPago
        cur.execute("""
            SELECT DATE(fecha) AS fecha, UPPER(TRIM(tipo)) AS tipo, SUM(importe) AS monto
            FROM mercadopago_trns
            WHERE local = %s AND DATE(fecha) BETWEEN %s AND %s
            GROUP BY DATE(fecha), UPPER(TRIM(tipo))
        """, (local, fecha_desde, fecha_hasta))
        for r in cur.fetchall() or []:
            m = float(r['monto'] or 0)
            if m == 0:
                continue
            tipo = 'PROPINA' if r['tipo'] == 'TIP' else 'MP'
            medios.append([r['fecha'], tipo, 'MercadoPago', m])

        # Rappi / PedidosYa
        for tabla, tipo, etiq in (('rappi_trns', 'RAPPI', 'Rappi'), ('pedidosya_trns', 'PEDIDOSYA', 'PedidosYa')):
            cur.execute(f"""
                SELECT DATE(fecha) AS fecha, SUM(monto) AS monto
                FROM {tabla} WHERE local = %s AND DATE(fecha) BETWEEN %s AND %s
                GROUP BY DATE(fecha)
            """, (local, fecha_desde, fecha_hasta))
            for r in cur.fetchall() or []:
                m = float(r['monto'] or 0)
                if m != 0:
                    medios.append([r['fecha'], tipo, etiq, m])

        # Cuentas corrientes
        cur.execute("""
            SELECT DATE(fecha) AS fecha,
                   COALESCE(NULLIF(TRIM(comentario),''), CONCAT('Cliente ', COALESCE(cliente_id,''))) AS descripcion,
                   SUM(monto) AS monto
            FROM cuentas_corrientes_trns
            WHERE local = %s AND DATE(fecha) BETWEEN %s AND %s
              AND COALESCE(estado, 'ok') <> 'eliminado'
            GROUP BY DATE(fecha), descripcion
        """, (local, fecha_desde, fecha_hasta))
        for r in cur.fetchall() or []:
            m = float(r['monto'] or 0)
            if m != 0:
                medios.append([r['fecha'], 'CTA CTE', (r['descripcion'] or 'Cuenta corriente'), m])

        medios.sort(key=lambda x: (x[0].isoformat(), str(x[1]), str(x[2])))
        for f in medios:
            ws2.append([f[0].isoformat(), f[1], f[2], float(f[3] or 0)])
        _autosize(ws2)

        # ── Hoja 3: Gastos (detalle por gasto) ──
        ws3 = wb.create_sheet("Gastos")
        _header(ws3, ["Fecha", "Tipo de gasto", "Detalle", "Monto"])
        cur.execute("""
            SELECT DATE(fecha) AS fecha, tipo,
                   COALESCE(NULLIF(TRIM(observaciones),''), '') AS detalle, monto
            FROM gastos_trns
            WHERE local = %s AND DATE(fecha) BETWEEN %s AND %s
            ORDER BY DATE(fecha), tipo
        """, (local, fecha_desde, fecha_hasta))
        tot_g = 0.0
        for r in cur.fetchall() or []:
            m = float(r['monto'] or 0); tot_g += m
            ws3.append([r['fecha'].isoformat(), r['tipo'] or '', r['detalle'] or '', m])
        ws3.append(["TOTAL", "", "", round(tot_g, 2)])
        ws3.cell(row=ws3.max_row, column=1).font = Font(bold=True)
        ws3.cell(row=ws3.max_row, column=4).font = Font(bold=True)
        _autosize(ws3)

        bio = BytesIO()
        wb.save(bio)
        bio.seek(0)
        filename = "fabric_sushi_" + fecha_desde.isoformat() + "_a_" + fecha_hasta.isoformat() + ".xlsx"
        return Response(
            bio.read(),
            mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            headers={'Content-Disposition': 'attachment; filename="' + filename + '"'}
        )
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify(success=False, msg=str(e)), 500
    finally:
        try: cur.close()
        except Exception: pass
        try: conn.close()
        except Exception: pass
