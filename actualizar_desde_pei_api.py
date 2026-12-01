#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Actualiza FP2026 directamente desde la API de PEI.

Genera el mismo datos.json que el flujo manual con Excel, pero toma los
otorgamientos desde PEI. No guarda credenciales en el repositorio: lee todo
desde variables de entorno o desde un archivo .env local.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib import error, request

from generar_reportes_publicados import main as generar_reportes
from procesar_excel_cfi import (
    CODIGOS_VALIDOS,
    CUATRI_DESDE,
    CUATRI_HASTA,
    aplicar_metas,
    build_json,
    extraer_codigo,
    round1,
)


DEFAULT_BASE_URL = "https://pei-api.cfi.org.ar"
DEFAULT_ESTADO_ID = 26
DEFAULT_TARGET_YEAR = 2026
TIMEOUT_SECONDS = 60


def load_env_file(path: Path) -> None:
    if not path.exists():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def get_env(name: str, default: str = "", required: bool = False) -> str:
    value = os.getenv(name, default).strip()
    if required and not value:
        raise RuntimeError(f"Falta la variable de entorno {name}")
    return value


def get_int_env(name: str, default: int) -> int:
    raw = get_env(name, str(default))
    try:
        return int(raw)
    except ValueError as exc:
        raise RuntimeError(f"La variable {name} debe ser un numero entero: {raw}") from exc


def pei_request(method: str, url: str, token: str = "", payload: dict[str, Any] | None = None) -> Any:
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = request.Request(url, data=data, headers=headers, method=method)
    try:
        with request.urlopen(req, timeout=TIMEOUT_SECONDS) as response:
            body = response.read().decode("utf-8")
            return json.loads(body) if body else None
    except error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="ignore")
        raise RuntimeError(f"HTTP {exc.code} consultando {url}: {detail[:800]}") from exc
    except error.URLError as exc:
        raise RuntimeError(f"No se pudo conectar con {url}: {exc}") from exc


def request_fresh_token(base_url: str) -> str:
    api_key = get_env("PEI_CLIENT_API_KEY", required=True)
    security_id = get_env("PEI_CLIENT_SECURITY_ID", required=True)
    payload = {
        "apellido": get_env("PEI_APELLIDO", required=True),
        "displayName": get_env("PEI_DISPLAY_NAME", required=True),
        "email": get_env("PEI_EMAIL", get_env("PEI_USERNAME"), required=True),
        "nombre": get_env("PEI_NOMBRE", required=True),
    }
    data = json.dumps(payload).encode("utf-8")
    req = request.Request(
        f"{base_url}/usuarios/token",
        data=data,
        headers={
            "Content-Type": "application/json",
            "pei-api-key": api_key,
            "pei-security-id": security_id,
        },
        method="POST",
    )
    try:
        with request.urlopen(req, timeout=TIMEOUT_SECONDS) as response:
            parsed = json.loads(response.read().decode("utf-8") or "{}")
    except error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="ignore")
        raise RuntimeError(f"HTTP {exc.code} renovando token PEI: {detail[:800]}") from exc
    token = str(parsed.get("accessToken") or "").strip()
    if not token:
        raise RuntimeError("PEI no devolvio accessToken")
    return token


def resolve_token(base_url: str) -> tuple[str, str]:
    try:
        return request_fresh_token(base_url), "renovado"
    except Exception as exc:
        fallback = get_env("PEI_ACCESS_TOKEN")
        if fallback:
            print(f"AVISO: no se pudo renovar token PEI ({exc}); uso PEI_ACCESS_TOKEN.")
            return fallback, "fallback"
        raise


def parse_fecha(raw_value: Any) -> datetime | None:
    if not raw_value:
        return None
    value = str(raw_value).strip()
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed


def fetch_workflow_items(base_url: str, token: str, estado_id: int, fecha_desde: str, fecha_hasta: str) -> list[dict[str, Any]]:
    payload = {
        "idEstadoAnalizado": estado_id,
        "fechaDesde": fecha_desde,
        "fechaHasta": fecha_hasta,
    }
    errors: list[str] = []
    for path in (
        "/Reportes/WorkflowAnalisisRiesgos",
        "/reportes/WorkflowAnalisisRiesgos",
        "/reportes/workflowanalisisriesgos",
    ):
        try:
            data = pei_request("POST", f"{base_url}{path}", token, payload)
            if isinstance(data, list):
                return data
        except Exception as exc:
            errors.append(f"{path}: {exc}")
    for path in (
        f"/WorkflowAnalisisRiesgos/enbloque/{estado_id}",
        f"/workflowanalisisriesgos/enbloque/{estado_id}",
    ):
        try:
            data = pei_request("POST", f"{base_url}{path}", token, payload)
            if isinstance(data, list):
                return data
        except Exception as exc:
            errors.append(f"{path}: {exc}")
    raise RuntimeError("No se pudo obtener WorkflowAnalisisRiesgos: " + " | ".join(errors))


def fetch_exclusiones_sigi(base_url: str, api_key: str) -> set[str]:
    """Expedientes que SIGI no cuenta como aprobados (retirados o cancelados
    —). El reporte del PEI no trae el estado del expediente, así que sin esta
    lista el dashboard sumaba créditos que ya no existen. Si SIGI no responde,
    se corta la corrida: mejor no publicar que publicar un número inflado."""
    url = f"{base_url.rstrip('/')}/api/sigi/fp2026-exclusiones"
    req = request.Request(url, headers={"X-API-Key": api_key, "Accept": "application/json"}, method="GET")
    try:
        with request.urlopen(req, timeout=60) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except error.HTTPError as exc:
        raise RuntimeError(f"HTTP {exc.code} consultando exclusiones en SIGI ({url})") from exc
    except error.URLError as exc:
        raise RuntimeError(f"No se pudo conectar con SIGI ({url}): {exc}") from exc
    excluidos = {str(e.get("expediente") or "").strip().upper() for e in data.get("expedientes", [])}
    print(f"Exclusiones SIGI ({data.get('generado', '?')}): {len(excluidos)} expedientes retirados/cancelados/mora")
    return excluidos


def fetch_metas_sigi(base_url: str, api_key: str) -> dict[str, dict[str, float]]:
    """Metas FP2026 vigentes en SIGI (Admin → Metas FP2026), en millones de pesos:
    {"BA": {"anual": 34000.0, "cuatrimestral": 11333.3}, ...}. SIGI es la fuente: las de procesar_excel_cfi quedan
    solo como respaldo. Falla (RuntimeError) si SIGI no responde o la respuesta no trae las 23 provincias con
    montos válidos; quien llama decide qué hacer."""
    url = f"{base_url.rstrip('/')}/api/sigi/fp2026-metas"
    req = request.Request(url, headers={"X-API-Key": api_key, "Accept": "application/json"}, method="GET")
    try:
        with request.urlopen(req, timeout=60) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except error.HTTPError as exc:
        raise RuntimeError(f"HTTP {exc.code} consultando metas en SIGI ({url})") from exc
    except (error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"No se pudieron leer las metas de SIGI ({url}): {exc}") from exc
    crudas = data.get("metas") if isinstance(data, dict) else None
    if not isinstance(crudas, dict):
        raise RuntimeError(f"Respuesta de metas de SIGI sin el bloque 'metas' ({url})")
    metas: dict[str, dict[str, float]] = {}
    for codigo in CODIGOS_VALIDOS:
        fila = crudas.get(codigo) or {}
        try:
            anual, cuatri = float(fila["anual"]), float(fila["cuatrimestral"])
        except (KeyError, TypeError, ValueError):
            raise RuntimeError(f"Metas de SIGI: falta o es inválida la provincia {codigo}")
        if anual <= 0 or cuatri <= 0:
            raise RuntimeError(f"Metas de SIGI: meta no positiva para {codigo} ({anual} / {cuatri})")
        metas[codigo] = {"anual": anual, "cuatrimestral": cuatri}
    print(f"Metas SIGI ({data.get('generado', '?')}): {len(metas)} provincias, "
          f"total anual ${round1(sum(m['anual'] for m in metas.values()))}M")
    return metas


def metas_de_datos_previos(datos_previos: dict | None) -> dict[str, dict[str, float]]:
    """Las metas que ya estaban publicadas en datos.json, para no pisarlas si SIGI no responde."""
    metas: dict[str, dict[str, float]] = {}
    for fila in (datos_previos or {}).get("provincias") or []:
        try:
            metas[fila["codigo"]] = {"anual": float(fila["meta_anual"]), "cuatrimestral": float(fila["meta_cuatrimestral"])}
        except (KeyError, TypeError, ValueError):
            continue
    return metas


def unique_key(item: dict[str, Any]) -> tuple[str, str, str, float, str]:
    return (
        str(item.get("denominacionSolicitud") or "").strip().upper(),
        str(item.get("fechaResolucion") or "").strip(),
        str(item.get("razonSocial") or "").strip().upper(),
        float(item.get("importeSolicitado") or 0),
        str(item.get("tipoAprobado") or "").strip().upper(),
    )


def build_from_api(items: list[dict[str, Any]], target_year: int, excluidos: set[str] | None = None):
    por_provincia = {
        codigo: {
            "monto": 0.0,
            "cantidad": 0,
            "monto_cuatrimestral": 0.0,
            "cantidad_cuatrimestral": 0,
            "items": [],
        }
        for codigo in CODIGOS_VALIDOS
    }
    por_mes: dict[str, dict[str, float | int]] = {}
    fecha_max = None
    vistos: set[tuple[str, str, str, float, str]] = set()
    filas_2026 = 0
    duplicados = 0
    omitidos = 0
    excluidos = excluidos or set()
    retirados = 0
    en_dolares = 0

    for item in items:
        fecha = parse_fecha(item.get("fechaResolucion"))
        if not fecha or fecha.year != target_year:
            continue
        denominacion = str(item.get("denominacionSolicitud") or "").strip().upper()
        # Misma definición de "aprobado" que SIGI Móvil y el panel de Jefatura:
        # sin retirados/cancelados/mora y sin la línea de exportación 2002 (es
        # en dólares: sumarla a valor nominal como pesos no tiene sentido).
        if denominacion in excluidos:
            retirados += 1
            continue
        if denominacion.startswith("2002-"):
            en_dolares += 1
            continue
        key = unique_key(item)
        if key in vistos:
            duplicados += 1
            continue
        vistos.add(key)

        codigo = extraer_codigo(item.get("denominacionSolicitud"))
        if not codigo or codigo not in por_provincia:
            omitidos += 1
            continue

        filas_2026 += 1
        fecha_max = fecha if fecha_max is None or fecha > fecha_max else fecha_max
        importe = round1(float(item.get("importeSolicitado") or 0) / 1_000_000)
        provincia = por_provincia[codigo]
        provincia["monto"] = round1(provincia["monto"] + importe)
        provincia["cantidad"] += 1

        if CUATRI_DESDE <= fecha <= CUATRI_HASTA:
            provincia["monto_cuatrimestral"] = round1(provincia["monto_cuatrimestral"] + importe)
            provincia["cantidad_cuatrimestral"] += 1

        mes_key = f"{fecha.year}-{fecha.month:02d}"
        por_mes.setdefault(mes_key, {"monto": 0.0, "cantidad": 0})
        por_mes[mes_key]["monto"] = round1(float(por_mes[mes_key]["monto"]) + importe)
        por_mes[mes_key]["cantidad"] = int(por_mes[mes_key]["cantidad"]) + 1

        provincia["items"].append(
            {
                "denominacion": item.get("denominacionSolicitud"),
                "razon_social": item.get("razonSocial"),
                "fecha_resolucion": fecha.strftime("%Y-%m-%d"),
                "usuario_resolucion": item.get("usuarioResolucion"),
                "importe": importe,
                "linea": item.get("linea"),
                "sublinea": item.get("sublinea"),
                "programa": item.get("programa"),
                "tipo_contragarantia": item.get("tipoContragarantia"),
            }
        )

    print(f"Items PEI recibidos: {len(items)}")
    print(f"Filas {target_year} usadas: {filas_2026}")
    print(f"Duplicados omitidos: {duplicados}")
    print(f"Retirados/cancelados omitidos (según SIGI): {retirados}")
    print(f"Línea 2002 (USD) omitidos: {en_dolares}")
    print(f"Omitidos por provincia/datos: {omitidos}")
    return por_provincia, por_mes, fecha_max


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--env-file", default=os.getenv("PEI_ENV_FILE", ""))
    parser.add_argument("--skip-reports", action="store_true")
    args = parser.parse_args()

    local_env = Path(args.env_file) if args.env_file else Path.home() / "ESTADISTICAS_FP/config/pei.env"
    load_env_file(local_env)

    base_url = get_env("PEI_BASE_URL", DEFAULT_BASE_URL).rstrip("/")
    estado_id = get_int_env("PEI_ESTADO_ID", DEFAULT_ESTADO_ID)
    target_year = get_int_env("PEI_TARGET_YEAR", DEFAULT_TARGET_YEAR)
    fecha_desde = datetime(target_year, 1, 1, tzinfo=timezone.utc)
    fecha_hasta = datetime.now(timezone.utc)

    print("Actualizando FP2026 desde PEI")
    print(f"Base URL: {base_url}")
    print(f"Estado: {estado_id}")
    print(f"Rango: {fecha_desde.isoformat()} -> {fecha_hasta.isoformat()}")

    token, token_mode = resolve_token(base_url)
    print(f"Token PEI listo: {token_mode}")

    items = fetch_workflow_items(base_url, token, estado_id, fecha_desde.isoformat(), fecha_hasta.isoformat())
    sigi_url = get_env("SIGI_BASE_URL", "https://cfi-fp.up.railway.app")
    sigi_key = get_env("SIGI_API_KEY", required=True)
    excluidos = fetch_exclusiones_sigi(sigi_url, sigi_key)
    por_provincia, por_mes, fecha_max = build_from_api(items, target_year, excluidos)
    datos = build_json(por_provincia, por_mes, fecha_max)

    data_path = Path("datos.json")
    datos_previos = None
    if data_path.exists():
        try:
            datos_previos = json.loads(data_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            datos_previos = None

    # Metas: las de SIGI. Si SIGI no responde, se dejan las que ya estaban publicadas y se avisa del error
    # (anotación ::error:: en el run de GitHub Actions); los montos se actualizan igual.
    try:
        metas = fetch_metas_sigi(sigi_url, sigi_key)
    except RuntimeError as exc:
        print(f"::error title=Metas de SIGI::{exc}. Se mantienen las metas publicadas anteriormente.", file=sys.stderr)
        metas = metas_de_datos_previos(datos_previos)
    aplicar_metas(datos, metas)

    if datos_previos is not None:
        if datos_previos == datos:
            print("Sin cambios en datos.json; no se regeneran reportes.")
            return 0

    data_path.write_text(json.dumps(datos, ensure_ascii=False, indent=2), encoding="utf-8")
    print(
        "Datos generados:",
        datos["fecha_actualizacion"],
        f"${datos['total']['monto']}M",
        f"{datos['total']['creditos']} creditos",
        f"Jul-Oct ${datos['total']['monto_cuatrimestral']}M",
        f"{datos['total']['creditos_cuatrimestral']} creditos",
    )

    if not args.skip_reports:
        generar_reportes()
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)
