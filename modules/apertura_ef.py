"""
Apertura de EF (pesos y USD): informe diario editable tipo planilla sobre las remesas de BOX.

Como funciona:
- Hay un informe por divisa y fecha de sello (apef_informes). Mientras esta abierto se arma
  en vivo con las remesas de BOX del periodo; al enviarlo se congela (snapshot) y no cambia mas.
- El siguiente informe arranca del ultimo ENVIADO: su "saldo anterior" es el "saldo a retirar"
  de aquel, y su periodo son los dias desde el ultimo dia informado hasta ayer.
- "Saldo a retirar" son las remesas tildadas como "queda en el local" en el informe. No depende
  de la marca de retirada de BOX (la operacion no la mantiene bien).
- Las remesas se leen de remesas_trns y NUNCA se modifican desde aca: las correcciones van a
  apef_filas (una fila por remesa corregida, solo con los campos tocados; NULL = sin corregir)
  y todo cambio queda en apef_auditoria. Las filas agregadas a mano no tienen remesa_id.
"""
from __future__ import annotations

import io
import json
from datetime import date, datetime, timedelta
from urllib.parse import quote

from flask import Blueprint, jsonify, render_template, request, send_file, session

from app import get_db_connection, login_required, role_min_required

apertura_ef_bp = Blueprint("apertura_ef", __name__)

NIVEL_MINIMO = 3
LOCALES_EXCLUIDOS = {"Local_Test", "Tostado", "Alma Cerrito", "Alma Esmeralda"}
SEGMENTO_2 = ["Nomade", "Polo House"]
SEGMENTO_3 = ["Narda Sucre"]
# Locales donde la remesa del turno noche del ultimo dia queda sin retirar: es solo la
# sugerencia inicial de "queda en el local"; en el informe se puede tildar cualquier remesa.
LOCALES_QUEDA_NOCHE = {"Ribs Infanta", "W Infanta"}
MAX_DIAS_VENTANA = 10

CAMPOS = ("local", "fecha", "caja", "turno", "nro_remesa", "precinto", "monto", "conversion", "observacion")
CAMPOS_SOLO_MANUAL = {"caja", "turno"}
LARGO_TEXTO = {"local": 60, "caja": 20, "turno": 50, "nro_remesa": 50, "precinto": 50, "observacion": 255}

_SQL_TABLAS = (
    """
    CREATE TABLE IF NOT EXISTS apef_filas (
        id INT AUTO_INCREMENT PRIMARY KEY,
        remesa_id INT NULL,
        divisa VARCHAR(3) NOT NULL DEFAULT 'ARS',
        local VARCHAR(60) NULL,
        fecha DATE NULL,
        caja VARCHAR(20) NULL,
        turno VARCHAR(50) NULL,
        nro_remesa VARCHAR(50) NULL,
        precinto VARCHAR(50) NULL,
        monto DECIMAL(15,2) NULL,
        conversion DECIMAL(15,2) NULL,
        observacion VARCHAR(255) NULL,
        excluida TINYINT NOT NULL DEFAULT 0,
        creado_por VARCHAR(80) NULL,
        creado_en DATETIME NULL,
        modificado_por VARCHAR(80) NULL,
        modificado_en DATETIME NULL,
        UNIQUE KEY uk_apef_remesa (remesa_id),
        KEY idx_apef_fecha (divisa, fecha)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci
    """,
    """
    CREATE TABLE IF NOT EXISTS apef_informes (
        id INT AUTO_INCREMENT PRIMARY KEY,
        divisa VARCHAR(3) NOT NULL,
        fecha_sello DATE NOT NULL,
        desde DATE NOT NULL,
        hasta DATE NOT NULL,
        estado VARCHAR(10) NOT NULL DEFAULT 'abierto',
        creado_por VARCHAR(80) NULL,
        creado_en DATETIME NULL,
        enviado_por VARCHAR(80) NULL,
        enviado_en DATETIME NULL,
        snapshot LONGTEXT NULL,
        UNIQUE KEY uk_apef_informe (divisa, fecha_sello)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci
    """,
    """
    CREATE TABLE IF NOT EXISTS apef_informe_locales (
        informe_id INT NOT NULL,
        local VARCHAR(60) NOT NULL,
        saldo_anterior DECIMAL(15,2) NULL,
        PRIMARY KEY (informe_id, local)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci
    """,
    """
    CREATE TABLE IF NOT EXISTS apef_informe_quedan (
        informe_id INT NOT NULL,
        clave VARCHAR(20) NOT NULL,
        queda TINYINT NOT NULL,
        PRIMARY KEY (informe_id, clave)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci
    """,
    """
    CREATE TABLE IF NOT EXISTS apef_informe_rezagadas (
        informe_id INT NOT NULL,
        clave VARCHAR(20) NOT NULL,
        local VARCHAR(60) NOT NULL,
        fecha DATE NULL,
        nro_remesa VARCHAR(50) NULL,
        diferencia DECIMAL(15,2) NOT NULL,
        PRIMARY KEY (informe_id, clave)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci
    """,
    """
    CREATE TABLE IF NOT EXISTS apef_auditoria (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,
        informe_id INT NULL,
        fila_id INT NULL,
        remesa_id INT NULL,
        divisa VARCHAR(3) NULL,
        local VARCHAR(60) NULL,
        fecha DATE NULL,
        nro_remesa VARCHAR(50) NULL,
        accion VARCHAR(20) NOT NULL,
        campo VARCHAR(30) NULL,
        valor_anterior VARCHAR(255) NULL,
        valor_nuevo VARCHAR(255) NULL,
        usuario VARCHAR(80) NULL,
        fecha_hora DATETIME NOT NULL,
        KEY idx_apefaud_informe (informe_id),
        KEY idx_apefaud_fila (fila_id),
        KEY idx_apefaud_remesa (remesa_id)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci
    """,
)
_tablas_ok = False


def _ensure_tablas(conn):
    global _tablas_ok
    if _tablas_ok:
        return
    cur = conn.cursor()
    for sql in _SQL_TABLAS:
        cur.execute(sql)
    conn.commit()
    cur.close()
    _tablas_ok = True


class ErrorValidacion(Exception):
    pass


# ----------------------------------------------------------------------------------
# Normalizacion
# ----------------------------------------------------------------------------------
def _divisa_req(valor):
    return "USD" if (valor or "").strip().upper() == "USD" else "ARS"


def _cond_divisa(divisa):
    return "divisa = 'USD'" if divisa == "USD" else "(divisa IS NULL OR divisa = '' OR divisa = 'ARS')"


def _parse_fecha(txt):
    try:
        return datetime.strptime(str(txt or "").strip()[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def _a_fecha(v):
    if v is None:
        return None
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    return _parse_fecha(v)


def _retirada_box(r):
    estado = (r.get("estado_contable") or "Local").strip().lower()
    if estado != "local":
        return True
    return str(r.get("retirada") or "").strip().lower() not in ("", "0", "no", "none")


def _parse_bool(valor):
    if isinstance(valor, str):
        return valor.strip().lower() in ("1", "si", "sí", "true", "s", "x")
    return bool(valor)


def _parse_monto(valor, nombre="El monto"):
    try:
        n = round(float(valor), 2)
    except (TypeError, ValueError):
        raise ErrorValidacion(f"{nombre} tiene que ser un número")
    if n != n or abs(n) >= 10 ** 12:
        raise ErrorValidacion(f"{nombre} está fuera de rango")
    return n


def _parse_valor(campo, valor, locales_validos=None):
    if campo in ("monto", "conversion"):
        return _parse_monto(valor, "El monto" if campo == "monto" else "El equivalente en pesos")
    if campo == "fecha":
        f = _parse_fecha(valor)
        if not f or f.year < 2020 or f.year > 2100:
            raise ErrorValidacion("Fecha inválida")
        return f
    txt = ("" if valor is None else str(valor)).strip()
    if len(txt) > LARGO_TEXTO[campo]:
        raise ErrorValidacion(f"Texto demasiado largo (máximo {LARGO_TEXTO[campo]} caracteres)")
    if campo == "local":
        if not txt:
            raise ErrorValidacion("El local no puede quedar vacío")
        if locales_validos is not None:
            por_minuscula = {l.lower(): l for l in locales_validos}
            if txt.lower() not in por_minuscula:
                raise ErrorValidacion(f"Local inexistente: {txt}")
            txt = por_minuscula[txt.lower()]
    return txt


def _txt(v):
    if v is None:
        return ""
    if isinstance(v, bool):
        return "Sí" if v else "No"
    if isinstance(v, float):
        return f"{v:.2f}"
    if isinstance(v, (date, datetime)):
        return v.isoformat()[:10]
    return str(v)


def _json(v):
    if isinstance(v, (date, datetime)):
        return v.isoformat()[:10]
    return v


def _trozos(lista, n=500):
    for i in range(0, len(lista), n):
        yield lista[i:i + n]


# ----------------------------------------------------------------------------------
# Remesas de BOX + correcciones
# ----------------------------------------------------------------------------------
_COLS_BASE = ("id, local, caja, turno, fecha, nro_remesa, precinto, monto, monto_usd, cotizacion_divisa, "
              "total_conversion, retirada, estado_contable, usuario, origen_anticipo_id, divisa")


def _valores_base(r, divisa):
    usd = divisa == "USD"
    monto = round(float((r.get("monto_usd") if usd else r.get("monto")) or 0), 2)
    conversion = None
    if usd:
        cot = float(r.get("cotizacion_divisa") or 0)
        conversion = round(float(r.get("total_conversion") or 0) or monto * cot, 2)
    return {
        "local": (r.get("local") or "").strip(),
        "fecha": _a_fecha(r.get("fecha")),
        "caja": (r.get("caja") or "").strip(),
        "turno": (r.get("turno") or "").strip(),
        "nro_remesa": (r.get("nro_remesa") or "").strip(),
        "precinto": (r.get("precinto") or "").strip(),
        "monto": monto,
        "conversion": conversion,
        "observacion": "",
    }


def _valor_override(campo, v):
    if campo in ("monto", "conversion"):
        return round(float(v), 2)
    if campo == "fecha":
        return _a_fecha(v)
    return str(v).strip()


def _fila(base, ov, divisa):
    """Fila efectiva: valores de BOX pisados por las correcciones. `orig` guarda el valor de
    BOX de cada campo corregido."""
    usd = divisa == "USD"
    b = _valores_base(base, divisa) if base else dict({c: None for c in CAMPOS}, monto=0.0, observacion="",
                                                       conversion=0.0 if usd else None)
    e, orig = dict(b), {}
    if ov:
        for c in CAMPOS:
            if ov.get(c) is None or (c == "conversion" and not usd):
                continue
            v = _valor_override(c, ov[c])
            if base and v != b[c]:
                orig[c] = b[c]
            e[c] = v
        if usd and base and "monto" in orig and ov.get("conversion") is None:
            cot = float(base.get("cotizacion_divisa") or 0)
            if cot:
                e["conversion"] = round(e["monto"] * cot, 2)
    e.update(
        key=f"r{base['id']}" if base else f"m{ov['id']}",
        remesa_id=base["id"] if base else None,
        fila_id=ov["id"] if ov else None,
        manual=base is None,
        excluida=bool(ov and ov.get("excluida")),
        orig=orig,
        anticipo=bool(base and base.get("origen_anticipo_id")),
        retirada_box=_retirada_box(base) if base else None,
        cotizacion=float(base["cotizacion_divisa"]) if base and base.get("cotizacion_divisa") else None,
        cargo=(base.get("usuario") if base else (ov.get("creado_por") if ov else "")) or "",
        modificado_por=(ov.get("modificado_por") if ov else None),
        modificado_en=(ov["modificado_en"].strftime("%Y-%m-%d %H:%M") if ov and ov.get("modificado_en") else None),
        ctx=({"local": b["local"], "caja": b["caja"], "turno": b["turno"], "fecha": b["fecha"]} if base else None),
    )
    return e


def _fila_json(f):
    out = {k: _json(v) for k, v in f.items() if k not in ("orig", "ctx")}
    out["orig"] = {k: _json(v) for k, v in f["orig"].items()}
    out["ctx"] = {k: _json(v) for k, v in f["ctx"].items()} if f["ctx"] else None
    return out


def _locales(cur):
    cur.execute("SELECT DISTINCT local FROM locales WHERE local IS NOT NULL AND local <> '' ORDER BY local")
    return [r["local"] for r in cur.fetchall() if r["local"] not in LOCALES_EXCLUIDOS]


def _dataset(conn, divisa, desde, hasta):
    """Filas efectivas (ya serializables) con fecha de caja dentro del periodo."""
    cur = conn.cursor(dictionary=True)
    cond = _cond_divisa(divisa)
    cur.execute(f"SELECT {_COLS_BASE} FROM remesas_trns WHERE {cond} AND fecha BETWEEN %s AND %s", (desde, hasta))
    base = {r["id"]: r for r in cur.fetchall()}

    overlays = {}
    for ids in _trozos(list(base.keys())):
        cur.execute(f"SELECT * FROM apef_filas WHERE remesa_id IN ({','.join(['%s'] * len(ids))})", ids)
        for o in cur.fetchall():
            overlays[o["id"]] = o
    cur.execute("SELECT * FROM apef_filas WHERE divisa = %s AND fecha BETWEEN %s AND %s", (divisa, desde, hasta))
    for o in cur.fetchall():
        overlays[o["id"]] = o
    faltan = [o["remesa_id"] for o in overlays.values() if o["remesa_id"] and o["remesa_id"] not in base]
    for ids in _trozos(faltan):
        cur.execute(f"SELECT {_COLS_BASE} FROM remesas_trns WHERE {cond} AND id IN ({','.join(['%s'] * len(ids))})", ids)
        for r in cur.fetchall():
            base[r["id"]] = r
    cur.close()

    por_remesa = {o["remesa_id"]: o for o in overlays.values() if o["remesa_id"]}
    candidatas = [_fila(r, por_remesa.get(rid), divisa) for rid, r in base.items()]
    candidatas += [_fila(None, o, divisa) for o in overlays.values() if not o["remesa_id"]]
    filas = [f for f in candidatas
             if f["fecha"] and desde <= f["fecha"] <= hasta and f["local"] not in LOCALES_EXCLUIDOS]
    filas.sort(key=lambda f: (f["local"].lower(), f["fecha"], f["caja"] or "", f["turno"] or "", f["key"]))
    return [_fila_json(f) for f in filas]


# ----------------------------------------------------------------------------------
# Informes
# ----------------------------------------------------------------------------------
_COLS_INFORME = "id, divisa, fecha_sello, desde, hasta, estado, creado_por, creado_en, enviado_por, enviado_en"


def _informe_get(cur, divisa, fecha):
    cur.execute(f"SELECT {_COLS_INFORME} FROM apef_informes WHERE divisa = %s AND fecha_sello = %s", (divisa, fecha))
    return cur.fetchone()


def _informe_anterior(cur, divisa, fecha):
    """Ultimo informe ENVIADO anterior a la fecha: de ahi salen el saldo anterior y el periodo."""
    cur.execute(f"SELECT {_COLS_INFORME} FROM apef_informes WHERE divisa = %s AND estado = 'enviado' AND fecha_sello < %s "
                "ORDER BY fecha_sello DESC LIMIT 1", (divisa, fecha))
    return cur.fetchone()


def _snapshot(cur, informe_id):
    cur.execute("SELECT snapshot FROM apef_informes WHERE id = %s", (informe_id,))
    r = cur.fetchone()
    try:
        return json.loads(r["snapshot"]) if r and r["snapshot"] else None
    except ValueError:
        return None


def _ventana_defecto(fecha, anterior):
    hasta = fecha - timedelta(days=1)
    if anterior and anterior["hasta"] < hasta:
        desde = max(anterior["hasta"] + timedelta(days=1), hasta - timedelta(days=MAX_DIAS_VENTANA - 1))
    elif anterior:
        desde = hasta
    else:
        desde = fecha - timedelta(days=3) if fecha.weekday() == 0 else hasta
    return desde, hasta


def _informe_asegurar(cur, divisa, fecha, usuario):
    """Informe abierto de esa fecha de sello: lo crea si no existe. Si ya se envio, no se toca."""
    inf = _informe_get(cur, divisa, fecha)
    if not inf:
        desde, hasta = _ventana_defecto(fecha, _informe_anterior(cur, divisa, fecha))
        cur.execute("INSERT INTO apef_informes (divisa, fecha_sello, desde, hasta, estado, creado_por, creado_en) "
                    "VALUES (%s, %s, %s, %s, 'abierto', %s, NOW())", (divisa, fecha, desde, hasta, usuario))
        inf = _informe_get(cur, divisa, fecha)
    if inf["estado"] == "enviado":
        raise ErrorValidacion("Este informe ya fue enviado: para modificarlo hay que reabrirlo")
    return inf


def _queda_defecto(f, hasta_iso):
    return (f["local"] in LOCALES_QUEDA_NOCHE and f["fecha"] == hasta_iso
            and "noche" in (f["turno"] or "").lower() and not f["manual"])


def _rezagadas(conn, divisa, anterior, snap, incluidas):
    """Diferencias entre lo que se mando en el informe anterior y lo que hay hoy para esos
    mismos dias (remesas cargadas o corregidas despues del envio)."""
    items = {}
    if anterior and snap:
        antes = {f["key"]: f for f in snap.get("filas", [])}
        ahora = {f["key"]: f for f in _dataset(conn, divisa, anterior["desde"], anterior["hasta"])}
        valor = lambda f: 0.0 if (not f or f["excluida"]) else float(f["monto"])
        for key in set(antes) | set(ahora):
            a, b = valor(antes.get(key)), valor(ahora.get(key))
            if abs(b - a) < 0.005:
                continue
            ref = ahora.get(key) or antes[key]
            motivo = "Cargada después del envío" if key not in antes else ("Ya no está" if key not in ahora else "Monto corregido")
            items[key] = dict(key=key, local=ref["local"], fecha=ref["fecha"], nro_remesa=ref["nro_remesa"],
                              antes=round(a, 2), ahora=round(b, 2), diferencia=round(b - a, 2), motivo=motivo, incluida=False)
    for key, inc in incluidas.items():
        if key in items:
            items[key]["incluida"] = True
            items[key]["diferencia"] = inc["diferencia"]
        else:
            items[key] = dict(key=key, local=inc["local"], fecha=_json(inc["fecha"]), nro_remesa=inc["nro_remesa"],
                              antes=None, ahora=None, diferencia=inc["diferencia"], motivo="Sumada antes", incluida=True)
    return sorted(items.values(), key=lambda x: (x["local"].lower(), x["fecha"] or "", x["key"]))


def _resumen(filas, locales, desde, hasta, arrastre, manual, rezagadas):
    dias = [(desde + timedelta(days=i)).isoformat() for i in range((hasta - desde).days + 1)]
    datos = {}

    def de(local):
        if local not in datos:
            datos[local] = {"arrastre": 0.0, "ajuste": 0.0, "manual": None, "efectivo": {k: 0.0 for k in dias},
                            "saldo_a_retirar": 0.0, "conversion": 0.0}
        return datos[local]

    for l in locales:
        de(l)
    for l, v in arrastre.items():
        if l not in LOCALES_EXCLUIDOS and v:
            de(l)["arrastre"] = float(v)
    for l, v in manual.items():
        de(l)["manual"] = float(v)
    for r in rezagadas:
        if r["incluida"]:
            de(r["local"])["ajuste"] += float(r["diferencia"])
    for f in filas:
        if f["excluida"]:
            continue
        d = de(f["local"])
        d["efectivo"][f["fecha"]] += f["monto"]
        d["conversion"] += f["conversion"] or 0
        if f.get("queda"):
            d["saldo_a_retirar"] += f["monto"]
    for d in datos.values():
        d["arrastre"], d["ajuste"] = round(d["arrastre"], 2), round(d["ajuste"], 2)
        d["saldo_anterior"] = round((d["manual"] if d["manual"] is not None else d["arrastre"]) + d["ajuste"], 2)
        d["efectivo"] = {k: round(v, 2) for k, v in d["efectivo"].items()}
        d["saldo_a_retirar"] = round(d["saldo_a_retirar"], 2)
        d["conversion"] = round(d["conversion"], 2)
        d["total"] = round(d["saldo_anterior"] + sum(d["efectivo"].values()), 2)
        d["ap_proyectada"] = round(d["total"] - d["saldo_a_retirar"], 2)
        d["vacio"] = not (d["saldo_anterior"] or d["total"] or d["saldo_a_retirar"] or any(d["efectivo"].values()))

    todos = sorted(datos.keys(), key=str.lower)
    seg2 = [l for l in SEGMENTO_2 if l in datos]
    seg3 = [l for l in SEGMENTO_3 if l in datos]
    seg1 = [l for l in todos if l not in seg2 and l not in seg3]
    segmentos = [{"nombre": "Principal", "locales": seg1}, {"nombre": "Segmento 2", "locales": seg2},
                 {"nombre": "Narda Sucre", "locales": seg3}]
    return {"dias": dias, "datos": datos, "segmentos": [s for s in segmentos if s["locales"]]}


def _meta_informe(inf, fecha, desde, hasta, anterior, sin_enviar):
    fh = lambda v: v.strftime("%Y-%m-%d %H:%M") if v else None
    return {
        "id": inf["id"] if inf else None,
        "estado": inf["estado"] if inf else "nuevo",
        "fecha": fecha.isoformat(), "desde": desde.isoformat(), "hasta": hasta.isoformat(),
        "creado_por": inf["creado_por"] if inf else None,
        "enviado_por": inf["enviado_por"] if inf else None,
        "enviado_en": fh(inf["enviado_en"]) if inf else None,
        "anterior": ({"fecha": anterior["fecha_sello"].isoformat(), "enviado_en": fh(anterior["enviado_en"]),
                      "enviado_por": anterior["enviado_por"]} if anterior else None),
        "sin_enviar": sin_enviar,
    }


def _armar(conn, divisa, fecha):
    """Informe completo de una fecha de sello: congelado si ya se envio, en vivo si no."""
    cur = conn.cursor(dictionary=True)
    inf = _informe_get(cur, divisa, fecha)
    anterior = _informe_anterior(cur, divisa, fecha)
    cur.execute("SELECT fecha_sello FROM apef_informes WHERE divisa = %s AND estado = 'abierto' AND fecha_sello < %s "
                "ORDER BY fecha_sello", (divisa, fecha))
    sin_enviar = [r["fecha_sello"].isoformat() for r in cur.fetchall()]
    locales = _locales(cur)

    if inf and inf["estado"] == "enviado":
        snap = _snapshot(cur, inf["id"]) or {}
        cur.close()
        return dict(success=True, divisa=divisa, locales=locales,
                    informe=_meta_informe(inf, fecha, inf["desde"], inf["hasta"], anterior, sin_enviar),
                    filas=snap.get("filas", []), resumen=snap.get("resumen"), rezagadas=snap.get("rezagadas", []))

    desde, hasta = (inf["desde"], inf["hasta"]) if inf else _ventana_defecto(fecha, anterior)
    filas = _dataset(conn, divisa, desde, hasta)
    explicitas, manual, incluidas = {}, {}, {}
    if inf:
        cur.execute("SELECT clave, queda FROM apef_informe_quedan WHERE informe_id = %s", (inf["id"],))
        explicitas = {r["clave"]: bool(r["queda"]) for r in cur.fetchall()}
        cur.execute("SELECT local, saldo_anterior FROM apef_informe_locales WHERE informe_id = %s AND saldo_anterior IS NOT NULL",
                    (inf["id"],))
        manual = {r["local"]: float(r["saldo_anterior"]) for r in cur.fetchall()}
        cur.execute("SELECT clave, local, fecha, nro_remesa, diferencia FROM apef_informe_rezagadas WHERE informe_id = %s",
                    (inf["id"],))
        incluidas = {r["clave"]: dict(r, diferencia=float(r["diferencia"])) for r in cur.fetchall()}
    for f in filas:
        f["queda_manual"] = f["key"] in explicitas
        f["queda"] = explicitas[f["key"]] if f["queda_manual"] else _queda_defecto(f, hasta.isoformat())

    snap_ant = _snapshot(cur, anterior["id"]) if anterior else None
    cur.close()
    arrastre = {l: d.get("saldo_a_retirar", 0) for l, d in ((snap_ant or {}).get("resumen") or {}).get("datos", {}).items()}
    rezagadas = _rezagadas(conn, divisa, anterior, snap_ant, incluidas)
    return dict(success=True, divisa=divisa, locales=locales,
                informe=_meta_informe(inf, fecha, desde, hasta, anterior, sin_enviar),
                filas=filas, resumen=_resumen(filas, locales, desde, hasta, arrastre, manual, rezagadas),
                rezagadas=rezagadas)


def _respuesta(conn, divisa, fecha, solo_keys=None, **extra):
    cuerpo = _armar(conn, divisa, fecha)
    if solo_keys is not None:
        presentes = {f["key"] for f in cuerpo["filas"]}
        cuerpo["filas_cambiadas"] = [f for f in cuerpo["filas"] if f["key"] in solo_keys]
        cuerpo["keys_fuera"] = [k for k in solo_keys if k not in presentes]
        del cuerpo["filas"]
    cuerpo.update(extra)
    return jsonify(cuerpo)


# ----------------------------------------------------------------------------------
# Escritura (nunca sobre remesas_trns)
# ----------------------------------------------------------------------------------
def _cargar_varios(cur, divisa, keys):
    """{key: [base, overlay]} de varias filas en pocas consultas."""
    ids_r = [int(k[1:]) for k in keys if k[:1] == "r" and k[1:].isdigit()]
    ids_m = [int(k[1:]) for k in keys if k[:1] == "m" and k[1:].isdigit()]
    out = {}
    for ids in _trozos(ids_r):
        marcas = ",".join(["%s"] * len(ids))
        cur.execute(f"SELECT {_COLS_BASE} FROM remesas_trns WHERE {_cond_divisa(divisa)} AND id IN ({marcas})", ids)
        for r in cur.fetchall():
            out[f"r{r['id']}"] = [r, None]
        cur.execute(f"SELECT * FROM apef_filas WHERE remesa_id IN ({marcas})", ids)
        for o in cur.fetchall():
            if f"r{o['remesa_id']}" in out:
                out[f"r{o['remesa_id']}"][1] = o
    for ids in _trozos(ids_m):
        cur.execute(f"SELECT * FROM apef_filas WHERE remesa_id IS NULL AND divisa = %s AND id IN ({','.join(['%s'] * len(ids))})",
                    [divisa] + ids)
        for o in cur.fetchall():
            out[f"m{o['id']}"] = [None, o]
    return out


def _cargar(cur, divisa, key, pre=None):
    tipo, num = (key or "")[:1], (key or "")[1:]
    if tipo not in ("r", "m") or not num.isdigit():
        raise ErrorValidacion("Fila inválida")
    par = (pre if pre is not None else _cargar_varios(cur, divisa, [key])).get(key)
    if not par:
        raise ErrorValidacion("La remesa ya no existe en BOX" if tipo == "r" else "La fila ya no existe")
    return par


def _asegurar_overlay(cur, par, divisa, usuario):
    if par[1]:
        return par[1]
    cur.execute(
        "INSERT INTO apef_filas (remesa_id, divisa, creado_por, creado_en, modificado_por, modificado_en) "
        "VALUES (%s, %s, %s, NOW(), %s, NOW()) ON DUPLICATE KEY UPDATE id = LAST_INSERT_ID(id)",
        (par[0]["id"], divisa, usuario, usuario))
    par[1] = dict({c: None for c in CAMPOS}, id=cur.lastrowid, remesa_id=par[0]["id"], excluida=0,
                  creado_por=usuario, modificado_por=usuario, modificado_en=None)
    return par[1]


_SQL_AUDITORIA = (
    "INSERT INTO apef_auditoria (informe_id, fila_id, remesa_id, divisa, local, fecha, nro_remesa, accion, campo, "
    "valor_anterior, valor_nuevo, usuario, fecha_hora) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,NOW())")


class _Ctx:
    """Contexto de una operacion de escritura: informe abierto, usuario y cola de auditoria."""

    def __init__(self, conn, cur, divisa, informe, usuario, locales):
        self.conn, self.cur, self.divisa, self.informe = conn, cur, divisa, informe
        self.usuario, self.locales, self.cola = usuario, locales, []

    def auditar(self, accion, campo, anterior, nuevo, f=None, fila_id=None):
        f = f or {}
        self.cola.append((self.informe["id"], fila_id, f.get("remesa_id"), self.divisa, f.get("local"), _a_fecha(f.get("fecha")),
                          f.get("nro_remesa"), accion, campo, _txt(anterior)[:255], _txt(nuevo)[:255], self.usuario))

    def volcar(self):
        for trozo in _trozos(self.cola):
            self.cur.executemany(_SQL_AUDITORIA, trozo)
        self.cola = []


def _guardar_campo(cx, key, campo, valor, pre=None):
    """Corrige un campo de una fila. Devuelve True si cambio algo."""
    if campo not in CAMPOS:
        raise ErrorValidacion("Campo no editable")
    if campo == "conversion" and cx.divisa != "USD":
        raise ErrorValidacion("El equivalente en pesos solo existe en el informe de USD")
    par = _cargar(cx.cur, cx.divisa, key, pre)
    base = par[0]
    if base and campo in CAMPOS_SOLO_MANUAL:
        raise ErrorValidacion("Caja y turno solo se editan en filas agregadas a mano")
    nuevo = _parse_valor(campo, valor, cx.locales)
    actual = _fila(base, par[1], cx.divisa)
    if nuevo == actual[campo]:
        return False
    ov = _asegurar_overlay(cx.cur, par, cx.divisa, cx.usuario)
    vuelve_a_box = bool(base) and nuevo == _valores_base(base, cx.divisa)[campo]
    guardado = None if vuelve_a_box else nuevo
    cx.cur.execute(f"UPDATE apef_filas SET `{campo}` = %s, modificado_por = %s, modificado_en = NOW() WHERE id = %s",
                   (guardado, cx.usuario, ov["id"]))
    ov[campo] = guardado
    cx.auditar("editar", campo, actual[campo], nuevo, actual, ov["id"])
    return True


def _guardar_queda(cx, key, valor, pre=None, explicitas=None):
    par = _cargar(cx.cur, cx.divisa, key, pre)
    actual = _fila_json(_fila(par[0], par[1], cx.divisa))
    quiere = _parse_bool(valor)
    if explicitas is None:
        cx.cur.execute("SELECT clave, queda FROM apef_informe_quedan WHERE informe_id = %s AND clave = %s", (cx.informe["id"], key))
        explicitas = {r["clave"]: bool(r["queda"]) for r in cx.cur.fetchall()}
    ahora = explicitas[key] if key in explicitas else _queda_defecto(actual, cx.informe["hasta"].isoformat())
    if ahora == quiere:
        return False
    cx.cur.execute("INSERT INTO apef_informe_quedan (informe_id, clave, queda) VALUES (%s, %s, %s) "
                   "ON DUPLICATE KEY UPDATE queda = VALUES(queda)", (cx.informe["id"], key, 1 if quiere else 0))
    explicitas[key] = quiere
    cx.auditar("queda", "queda", ahora, quiere, actual, actual["fila_id"])
    return True


def _accion_fila(cx, key, accion, pre=None):
    par = _cargar(cx.cur, cx.divisa, key, pre)
    base = par[0]
    actual = _fila(base, par[1], cx.divisa)
    if accion in ("excluir", "incluir"):
        quiere = accion == "excluir"
        if actual["excluida"] == quiere:
            return False
        ov = _asegurar_overlay(cx.cur, par, cx.divisa, cx.usuario)
        cx.cur.execute("UPDATE apef_filas SET excluida = %s, modificado_por = %s, modificado_en = NOW() WHERE id = %s",
                       (1 if quiere else 0, cx.usuario, ov["id"]))
        ov["excluida"] = 1 if quiere else 0
        cx.auditar(accion, None, "Incluida" if quiere else "Excluida", "Excluida" if quiere else "Incluida", actual, ov["id"])
        return True
    if accion == "revertir":
        ov = par[1]
        if not base or not ov or not (actual["orig"] or actual["excluida"] or actual["observacion"]):
            return False
        box = _fila(base, None, cx.divisa)
        for c in CAMPOS:
            if actual[c] != box[c]:
                cx.auditar("revertir", c, actual[c], box[c], actual, ov["id"])
        if actual["excluida"]:
            cx.auditar("revertir", None, "Excluida", "Incluida", actual, ov["id"])
        sets = ", ".join(f"`{c}` = NULL" for c in CAMPOS)
        cx.cur.execute(f"UPDATE apef_filas SET {sets}, excluida = 0, modificado_por = %s, modificado_en = NOW() WHERE id = %s",
                       (cx.usuario, ov["id"]))
        ov.update({c: None for c in CAMPOS}, excluida=0)
        return True
    raise ErrorValidacion("Acción inválida")


def _protegido(fn):
    return login_required(role_min_required(NIVEL_MINIMO)(fn))


def _escritura(operacion, exigir_abierto=True):
    """Corre `operacion(cx, data)` en una transaccion sobre el informe de la fecha pedida y devuelve
    el informe recalculado. `operacion` devuelve (keys_afectadas | None, extra)."""
    conn = get_db_connection()
    try:
        _ensure_tablas(conn)
        conn.autocommit = False
        data = request.get_json(silent=True) or {}
        divisa, fecha = _divisa_req(data.get("divisa")), _parse_fecha(data.get("fecha"))
        if not fecha:
            raise ErrorValidacion("Falta la fecha del informe")
        cur = conn.cursor(dictionary=True)
        usuario = session.get("username") or "?"
        informe = _informe_asegurar(cur, divisa, fecha, usuario) if exigir_abierto else _informe_get(cur, divisa, fecha)
        cx = _Ctx(conn, cur, divisa, informe, usuario, _locales(cur))
        keys, extra = operacion(cx, data)
        cx.volcar()
        conn.commit()
        cur.close()
        return _respuesta(conn, divisa, fecha, solo_keys=keys, **(extra or {}))
    except ErrorValidacion as e:
        conn.rollback()
        return jsonify(success=False, msg=str(e)), 400
    except Exception as e:
        conn.rollback()
        print(f"❌ apertura_ef escritura: {e}")
        return jsonify(success=False, msg="Error interno al guardar"), 500
    finally:
        conn.close()


# ----------------------------------------------------------------------------------
# Rutas
# ----------------------------------------------------------------------------------
@apertura_ef_bp.route("/reporteria/apertura-ef")
@_protegido
def apertura_ef_page():
    return render_template("apertura_ef.html", nivel_usuario=int(session.get("role_level") or 0))


@apertura_ef_bp.route("/api/apertura-ef/datos")
@_protegido
def apertura_ef_datos():
    divisa = _divisa_req(request.args.get("divisa"))
    fecha = _parse_fecha(request.args.get("fecha")) or datetime.now().date()
    conn = get_db_connection()
    try:
        _ensure_tablas(conn)
        return _respuesta(conn, divisa, fecha)
    except Exception as e:
        print(f"❌ apertura_ef datos: {e}")
        return jsonify(success=False, msg="Error interno al cargar el informe"), 500
    finally:
        conn.close()


@apertura_ef_bp.route("/api/apertura-ef/celda", methods=["POST"])
@_protegido
def apertura_ef_celda():
    def operacion(cx, data):
        key, campo = data.get("key"), data.get("campo")
        cambio = _guardar_queda(cx, key, data.get("valor")) if campo == "queda" else _guardar_campo(cx, key, campo, data.get("valor"))
        return {key}, {"cambio": cambio}
    return _escritura(operacion)


@apertura_ef_bp.route("/api/apertura-ef/fila", methods=["POST"])
@_protegido
def apertura_ef_fila_nueva():
    def operacion(cx, data):
        usd = cx.divisa == "USD"
        v = {c: _parse_valor(c, data.get("fecha_caja" if c == "fecha" else c), cx.locales) for c in CAMPOS if c != "conversion"}
        v["conversion"] = _parse_monto(data.get("conversion") or 0, "El equivalente en pesos") if usd else None
        cx.cur.execute(
            "INSERT INTO apef_filas (remesa_id, divisa, local, fecha, caja, turno, nro_remesa, precinto, monto, conversion, "
            "observacion, creado_por, creado_en, modificado_por, modificado_en) "
            "VALUES (NULL,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,NOW(),%s,NOW())",
            (cx.divisa, v["local"], v["fecha"], v["caja"], v["turno"], v["nro_remesa"], v["precinto"], v["monto"],
             v["conversion"], v["observacion"], cx.usuario, cx.usuario))
        fila_id = cx.cur.lastrowid
        cx.auditar("agregar", None, "", f"{v['local']} | {v['fecha']} | N° {v['nro_remesa'] or '-'} | {v['monto']:.2f}",
                   dict(v, remesa_id=None), fila_id)
        if _parse_bool(data.get("queda")):
            cx.cur.execute("INSERT INTO apef_informe_quedan (informe_id, clave, queda) VALUES (%s, %s, 1)",
                           (cx.informe["id"], f"m{fila_id}"))
        return None, {"key_nueva": f"m{fila_id}"}
    return _escritura(operacion)


@apertura_ef_bp.route("/api/apertura-ef/accion", methods=["POST"])
@_protegido
def apertura_ef_accion():
    def operacion(cx, data):
        keys = list(dict.fromkeys(k for k in (data.get("keys") or []) if isinstance(k, str)))[:3000]
        accion = (data.get("accion") or "").strip()
        if not keys:
            raise ErrorValidacion("No hay filas seleccionadas")
        pre, cambiadas = _cargar_varios(cx.cur, cx.divisa, keys), 0
        cx.cur.execute("SELECT clave, queda FROM apef_informe_quedan WHERE informe_id = %s", (cx.informe["id"],))
        explicitas = {r["clave"]: bool(r["queda"]) for r in cx.cur.fetchall()}
        for k in keys:
            if accion in ("queda_si", "queda_no"):
                hubo = _guardar_queda(cx, k, accion == "queda_si", pre, explicitas)
            else:
                hubo = _accion_fila(cx, k, accion, pre)
            cambiadas += 1 if hubo else 0
        return None, {"cambiadas": cambiadas}
    return _escritura(operacion)


@apertura_ef_bp.route("/api/apertura-ef/saldo", methods=["POST"])
@_protegido
def apertura_ef_saldo():
    """Saldo anterior de un local cargado a mano (valor vacio = volver al arrastre del informe anterior)."""
    def operacion(cx, data):
        local = _parse_valor("local", data.get("local"), cx.locales)
        crudo = data.get("valor")
        nuevo = None if crudo in (None, "") else _parse_monto(crudo, "El saldo anterior")
        cx.cur.execute("SELECT saldo_anterior FROM apef_informe_locales WHERE informe_id = %s AND local = %s",
                       (cx.informe["id"], local))
        r = cx.cur.fetchone()
        actual = float(r["saldo_anterior"]) if r and r["saldo_anterior"] is not None else None
        if actual != nuevo:
            cx.cur.execute("INSERT INTO apef_informe_locales (informe_id, local, saldo_anterior) VALUES (%s, %s, %s) "
                           "ON DUPLICATE KEY UPDATE saldo_anterior = VALUES(saldo_anterior)", (cx.informe["id"], local, nuevo))
            cx.auditar("saldo_anterior", "saldo_anterior", "(arrastre)" if actual is None else actual,
                       "(arrastre)" if nuevo is None else nuevo, {"local": local})
        return None, None
    return _escritura(operacion)


@apertura_ef_bp.route("/api/apertura-ef/periodo", methods=["POST"])
@_protegido
def apertura_ef_periodo():
    def operacion(cx, data):
        desde, hasta = _parse_fecha(data.get("desde")), _parse_fecha(data.get("hasta"))
        if not desde or not hasta:
            raise ErrorValidacion("Indicá las dos fechas del período")
        if desde > hasta:
            raise ErrorValidacion("La fecha 'desde' no puede ser posterior a 'hasta'")
        if (hasta - desde).days >= MAX_DIAS_VENTANA:
            raise ErrorValidacion(f"El período no puede superar {MAX_DIAS_VENTANA} días")
        inf = cx.informe
        if (desde, hasta) != (inf["desde"], inf["hasta"]):
            cx.cur.execute("UPDATE apef_informes SET desde = %s, hasta = %s WHERE id = %s", (desde, hasta, inf["id"]))
            cx.auditar("periodo", "periodo", f"{inf['desde']} a {inf['hasta']}", f"{desde} a {hasta}")
        return None, None
    return _escritura(operacion)


@apertura_ef_bp.route("/api/apertura-ef/rezagada", methods=["POST"])
@_protegido
def apertura_ef_rezagada():
    """Suma (o deja de sumar) al saldo anterior una diferencia aparecida despues del envio anterior."""
    def operacion(cx, data):
        key, incluir = str(data.get("key") or ""), _parse_bool(data.get("incluir"))
        inf = cx.informe
        cx.cur.execute("SELECT local, diferencia FROM apef_informe_rezagadas WHERE informe_id = %s AND clave = %s", (inf["id"], key))
        ya = cx.cur.fetchone()
        if incluir and not ya:
            anterior = _informe_anterior(cx.cur, cx.divisa, inf["fecha_sello"])
            snap = _snapshot(cx.cur, anterior["id"]) if anterior else None
            item = next((r for r in _rezagadas(cx.conn, cx.divisa, anterior, snap, {}) if r["key"] == key), None)
            if not item:
                raise ErrorValidacion("Esa diferencia ya no existe")
            cx.cur.execute("INSERT INTO apef_informe_rezagadas (informe_id, clave, local, fecha, nro_remesa, diferencia) "
                           "VALUES (%s, %s, %s, %s, %s, %s)",
                           (inf["id"], key, item["local"], item["fecha"], item["nro_remesa"], item["diferencia"]))
            cx.auditar("rezagada", "saldo_anterior", "No sumada", f"Sumada {item['diferencia']:.2f}", item)
        elif not incluir and ya:
            cx.cur.execute("DELETE FROM apef_informe_rezagadas WHERE informe_id = %s AND clave = %s", (inf["id"], key))
            cx.auditar("rezagada", "saldo_anterior", f"Sumada {float(ya['diferencia']):.2f}", "No sumada", {"local": ya["local"]})
        return None, None
    return _escritura(operacion)


@apertura_ef_bp.route("/api/apertura-ef/enviar", methods=["POST"])
@_protegido
def apertura_ef_enviar():
    """Congela el informe tal como esta: a partir de aca no cambia aunque cambie BOX."""
    def operacion(cx, data):
        cuerpo = _armar(cx.conn, cx.divisa, cx.informe["fecha_sello"])
        snap = json.dumps({"filas": cuerpo["filas"], "resumen": cuerpo["resumen"], "rezagadas": cuerpo["rezagadas"]},
                          ensure_ascii=False)
        cx.cur.execute("UPDATE apef_informes SET estado = 'enviado', enviado_por = %s, enviado_en = NOW(), snapshot = %s WHERE id = %s",
                       (cx.usuario, snap, cx.informe["id"]))
        cx.auditar("enviar", None, "Abierto", "Enviado")
        return None, None
    return _escritura(operacion)


@apertura_ef_bp.route("/api/apertura-ef/reabrir", methods=["POST"])
@_protegido
def apertura_ef_reabrir():
    def operacion(cx, data):
        inf = cx.informe
        if not inf or inf["estado"] != "enviado":
            raise ErrorValidacion("El informe no está enviado")
        cx.cur.execute("SELECT fecha_sello FROM apef_informes WHERE divisa = %s AND estado = 'enviado' AND fecha_sello > %s "
                       "ORDER BY fecha_sello LIMIT 1", (cx.divisa, inf["fecha_sello"]))
        posterior = cx.cur.fetchone()
        if posterior:
            raise ErrorValidacion("No se puede reabrir: ya hay un informe posterior enviado "
                                  f"({posterior['fecha_sello'].strftime('%d/%m/%Y')})")
        cx.cur.execute("UPDATE apef_informes SET estado = 'abierto', enviado_por = NULL, enviado_en = NULL, snapshot = NULL WHERE id = %s",
                       (inf["id"],))
        cx.auditar("reabrir", None, "Enviado", "Abierto")
        return None, None
    return _escritura(operacion, exigir_abierto=False)


@apertura_ef_bp.route("/api/apertura-ef/historial")
@_protegido
def apertura_ef_historial():
    divisa = _divisa_req(request.args.get("divisa"))
    key = (request.args.get("key") or "").strip()
    conn = get_db_connection()
    try:
        _ensure_tablas(conn)
        cur = conn.cursor(dictionary=True)
        cols = "id, fila_id, remesa_id, local, fecha, nro_remesa, accion, campo, valor_anterior, valor_nuevo, usuario, fecha_hora"
        if key[:1] == "r" and key[1:].isdigit():
            cur.execute(f"SELECT {cols} FROM apef_auditoria WHERE remesa_id = %s ORDER BY id DESC LIMIT 500", (int(key[1:]),))
        elif key[:1] == "m" and key[1:].isdigit():
            cur.execute(f"SELECT {cols} FROM apef_auditoria WHERE fila_id = %s AND remesa_id IS NULL ORDER BY id DESC LIMIT 500",
                        (int(key[1:]),))
        else:
            inf = _informe_get(cur, divisa, _parse_fecha(request.args.get("fecha")) or datetime.now().date())
            cur.execute(f"SELECT {cols} FROM apef_auditoria WHERE informe_id = %s ORDER BY id DESC LIMIT 3000", (inf["id"] if inf else 0,))
        items = []
        for r in cur.fetchall():
            r["fecha"] = _json(r["fecha"])
            r["fecha_hora"] = r["fecha_hora"].strftime("%Y-%m-%d %H:%M:%S") if r["fecha_hora"] else None
            r["key"] = f"r{r['remesa_id']}" if r["remesa_id"] else (f"m{r['fila_id']}" if r["fila_id"] else "")
            items.append(r)
        cur.close()
        return jsonify(success=True, items=items)
    except Exception as e:
        print(f"❌ apertura_ef historial: {e}")
        return jsonify(success=False, msg="Error interno"), 500
    finally:
        conn.close()


@apertura_ef_bp.route("/api/apertura-ef/imagenes")
@_protegido
def apertura_ef_imagenes():
    """Imagenes de remesas cargadas en BOX para una caja/turno/dia (o todo el local ese dia),
    mas las remesas de BOX de ese mismo contexto para comparar contra las fotos."""
    local = (request.args.get("local") or "").strip()
    fecha = _parse_fecha(request.args.get("fecha"))
    caja = (request.args.get("caja") or "").strip()
    turno = (request.args.get("turno") or "").strip()
    if not local or not fecha:
        return jsonify(success=False, msg="Faltan local y fecha"), 400
    por_caja = bool(caja and turno) and (request.args.get("alcance") or "caja") == "caja"
    conn = get_db_connection()
    try:
        cur = conn.cursor(dictionary=True)
        filtro, params = "", [local, fecha]
        if por_caja:
            filtro, params = " AND caja = %s AND turno = %s", [local, fecha, caja, turno]
        cur.execute(
            "SELECT id, caja, turno, gcs_path, original_name, mime, subido_por, subido_en FROM imagenes_adjuntos "
            f"WHERE tab = 'remesas' AND estado = 'active' AND local = %s AND fecha = %s{filtro} ORDER BY caja, turno, id",
            params)
        imagenes = [{
            "id": r["id"], "caja": r["caja"], "turno": r["turno"],
            "nombre": r["original_name"] or r["gcs_path"].rsplit("__", 1)[-1],
            "mime": r["mime"] or "",
            "url": "/files/view?id=" + quote(r["gcs_path"], safe=""),
            "subido_por": r["subido_por"],
            "subido_en": r["subido_en"].strftime("%Y-%m-%d %H:%M") if r["subido_en"] else None,
        } for r in cur.fetchall()]
        cur.execute(
            "SELECT id, caja, turno, nro_remesa, precinto, monto, monto_usd, divisa, origen_anticipo_id FROM remesas_trns "
            f"WHERE local = %s AND fecha = %s{filtro} ORDER BY caja, turno, id", params)
        remesas = [{
            "key": f"r{r['id']}", "caja": r["caja"], "turno": r["turno"],
            "nro_remesa": r["nro_remesa"], "precinto": r["precinto"],
            "divisa": "USD" if (r["divisa"] or "").upper() == "USD" else "ARS",
            "monto": float((r["monto_usd"] if (r["divisa"] or "").upper() == "USD" else r["monto"]) or 0),
            "anticipo": bool(r["origen_anticipo_id"]),
        } for r in cur.fetchall()]
        cur.close()
        return jsonify(success=True, imagenes=imagenes, remesas=remesas, por_caja=por_caja)
    except Exception as e:
        print(f"❌ apertura_ef imagenes: {e}")
        return jsonify(success=False, msg="Error interno"), 500
    finally:
        conn.close()


@apertura_ef_bp.route("/api/apertura-ef/excel")
@_protegido
def apertura_ef_excel():
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    divisa = _divisa_req(request.args.get("divisa"))
    fecha = _parse_fecha(request.args.get("fecha")) or datetime.now().date()
    todos = request.args.get("todos") == "1"
    conn = get_db_connection()
    try:
        _ensure_tablas(conn)
        cuerpo = _armar(conn, divisa, fecha)
        cur = conn.cursor(dictionary=True)
        cur.execute(
            "SELECT fecha_hora, usuario, local, fecha, nro_remesa, accion, campo, valor_anterior, valor_nuevo "
            "FROM apef_auditoria WHERE informe_id = %s ORDER BY id DESC LIMIT 5000", (cuerpo["informe"]["id"] or 0,))
        cambios = cur.fetchall()
        cur.close()
    finally:
        conn.close()

    resumen, filas, usd = cuerpo["resumen"] or {"dias": [], "datos": {}, "segmentos": []}, cuerpo["filas"], divisa == "USD"
    negrita, blanca = Font(bold=True), Font(bold=True, color="000000")
    cabecera, corregido = PatternFill("solid", fgColor="BFBFBF"), PatternFill("solid", fgColor="FEF3C7")
    fmt, fmt_fecha = '#,##0.00', "DD/MM/YYYY"

    def encabezar(ws, fila, titulos):
        for i, t in enumerate(titulos, 1):
            c = ws.cell(row=fila, column=i, value=t)
            c.font, c.fill, c.alignment = blanca, cabecera, Alignment(horizontal="center")

    wb = Workbook()
    ws = wb.active
    ws.title = "Saldos EFT"
    ws.cell(row=1, column=1, value="00 - Saldos EFT" + (" Dólares" if usd else "")).font = Font(bold=True, size=13)
    ws.cell(row=2, column=1, value=f"Período: {fecha.strftime('%m-%Y')}")
    dias = resumen["dias"]
    varios = len(dias) > 1
    titulos = ["Fecha Sello", "Locales", "Saldo Anterior"] + [_parse_fecha(d).strftime("%d/%m/%Y") for d in dias]
    titulos += (["Total FDS"] if varios else []) + ["Ap Proyectada"] + (["Tipo de Cambio"] if usd else []) + ["Saldo a retirar"]
    fila = 4
    for seg in resumen["segmentos"]:
        locales_seg = [l for l in seg["locales"] if todos or not resumen["datos"][l]["vacio"]]
        encabezar(ws, fila, titulos)
        fila += 1
        inicio = fila
        for local in locales_seg:
            d = resumen["datos"][local]
            valores = [fecha, local, d["saldo_anterior"]] + [d["efectivo"][k] for k in dias]
            valores += ([d["total"]] if varios else []) + [d["ap_proyectada"]] + ([d["conversion"]] if usd else []) + [d["saldo_a_retirar"]]
            for i, v in enumerate(valores, 1):
                c = ws.cell(row=fila, column=i, value=v)
                c.number_format = fmt_fecha if i == 1 else (fmt if i > 2 else "General")
            fila += 1
        ws.cell(row=fila, column=1, value="Total").font = negrita
        for i in range(3, len(titulos) + 1):
            letra = get_column_letter(i)
            c = ws.cell(row=fila, column=i, value=f"=SUM({letra}{inicio}:{letra}{fila - 1})" if fila > inicio else 0)
            c.font, c.number_format = negrita, fmt
        fila += 2
    ws.column_dimensions["A"].width, ws.column_dimensions["B"].width = 13, 30
    for i in range(3, len(titulos) + 1):
        ws.column_dimensions[get_column_letter(i)].width = 17

    wd = wb.create_sheet("Remesas")
    cols = ["Fecha caja", "Local", "Caja", "Turno", "N° remesa", "Precinto", "Monto"] + (["Equiv. pesos"] if usd else [])
    cols += ["Queda en el local", "Observación", "Origen", "Excluida", "Monto BOX", "Retirada en BOX", "Modificó", "Modificado"]
    encabezar(wd, 1, cols)
    col_de = {"fecha": 1, "local": 2, "nro_remesa": 5, "precinto": 6, "monto": 7, "conversion": 8}
    for n, f in enumerate(filas, 2):
        valores = [_parse_fecha(f["fecha"]), f["local"], f["caja"], f["turno"], f["nro_remesa"], f["precinto"], f["monto"]]
        valores += ([f["conversion"]] if usd else [])
        valores += ["Sí" if f.get("queda") else "", f["observacion"], "Manual" if f["manual"] else ("Anticipo" if f["anticipo"] else "BOX"),
                    "Sí" if f["excluida"] else "", f["orig"].get("monto"),
                    "" if f["retirada_box"] is None else ("Sí" if f["retirada_box"] else "No"), f["modificado_por"], f["modificado_en"]]
        for i, v in enumerate(valores, 1):
            c = wd.cell(row=n, column=i, value=v)
            if i == 1:
                c.number_format = fmt_fecha
            elif isinstance(v, float):
                c.number_format = fmt
        for campo in f["orig"]:
            if campo in col_de and (campo != "conversion" or usd):
                wd.cell(row=n, column=col_de[campo]).fill = corregido
    for i in range(1, len(cols) + 1):
        wd.column_dimensions[get_column_letter(i)].width = 16
    wd.column_dimensions["B"].width = 26
    wd.freeze_panes = "A2"

    wc = wb.create_sheet("Cambios")
    encabezar(wc, 1, ["Fecha y hora", "Usuario", "Local", "Fecha caja", "N° remesa", "Acción", "Campo", "Antes", "Después"])
    for n, r in enumerate(cambios, 2):
        valores = [r["fecha_hora"].strftime("%d/%m/%Y %H:%M:%S") if r["fecha_hora"] else "", r["usuario"], r["local"],
                   r["fecha"], r["nro_remesa"], r["accion"], r["campo"], r["valor_anterior"], r["valor_nuevo"]]
        for i, v in enumerate(valores, 1):
            c = wc.cell(row=n, column=i, value=v)
            if i == 4 and v:
                c.number_format = fmt_fecha
    for i, ancho in enumerate([20, 20, 26, 12, 14, 14, 16, 28, 28], 1):
        wc.column_dimensions[get_column_letter(i)].width = ancho
    wc.freeze_panes = "A2"

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return send_file(buf, as_attachment=True, download_name=f"Saldos_EFT_{divisa}_{fecha.isoformat()}.xlsx",
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
