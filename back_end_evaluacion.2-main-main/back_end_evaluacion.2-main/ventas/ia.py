"""Servicio de IA: arma datos reales de la tienda, consulta a Groq y valida la respuesta.

La clave de Groq (GROQ_API_KEY) vive solo en el backend, en una variable de entorno.
El cliente (React) nunca la ve: solo llama a nuestro endpoint protegido con JWT.
"""
import json
import logging
import os
import re
import socket
from datetime import timedelta
from urllib import error, request

from django.db.models import DecimalField, ExpressionWrapper, F, Sum
from django.utils import timezone

from .models import DetalleVenta, InformeIA, Producto, Venta

logger = logging.getLogger(__name__)

GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
MODELO_POR_DEFECTO = "openai/gpt-oss-20b"
DIAS_ANALISIS = 30
UMBRAL_STOCK_BAJO = 5
TIMEOUT_SEGUNDOS = 8  # Vercel corta las funciones lentas; preferimos fallar con un mensaje claro
PRIORIDADES = {"alta", "media", "baja"}

INSTRUCCIONES = (
    "Eres un asistente de análisis para una tienda pequeña. "
    "Usa SOLO los datos que te entregan; no inventes productos ni cifras. "
    "Responde en español y ÚNICAMENTE con un JSON válido, sin texto extra, con esta forma: "
    '{"resumen": "2 a 4 frases sobre cómo van las ventas", '
    '"recomendaciones": [{"producto": "nombre exacto del producto o null", '
    '"accion": "acción concreta y corta", "prioridad": "alta, media o baja"}]}. '
    "Entrega como máximo 5 recomendaciones, por ejemplo reponer stock bajo o "
    "destacar los productos que más se venden."
)


class ErrorIA(Exception):
    """Error controlado: lleva un mensaje comprensible y el código HTTP a devolver."""

    def __init__(self, mensaje, status=502):
        super().__init__(mensaje)
        self.mensaje = mensaje
        self.status = status


def armar_datos_tienda():
    """Resume ventas y stock REALES de la base de datos (poco texto para gastar pocos tokens)."""
    desde = timezone.now() - timedelta(days=DIAS_ANALISIS)
    detalles = DetalleVenta.objects.filter(venta__fecha__gte=desde)
    importe = ExpressionWrapper(
        F("cantidad") * F("precio_unitario"),
        output_field=DecimalField(max_digits=14, decimal_places=2),
    )

    if not Producto.objects.exists():
        raise ErrorIA("No hay productos registrados para analizar.", 400)

    mas_vendidos = list(
        detalles.values("producto__nombre", "producto__sku")
        .annotate(unidades=Sum("cantidad"), ingresos=Sum(importe))
        .order_by("-unidades")[:8]
    )
    stock_bajo = list(
        Producto.objects.filter(activo=True, stock__lte=UMBRAL_STOCK_BAJO)
        .order_by("stock")
        .values("nombre", "sku", "stock")[:10]
    )
    return {
        "periodo_dias": DIAS_ANALISIS,
        "cantidad_ventas": Venta.objects.filter(fecha__gte=desde).count(),
        "ingresos_totales": str(detalles.aggregate(t=Sum(importe))["t"] or 0),
        "productos_mas_vendidos": [
            {
                "producto": fila["producto__nombre"],
                "sku": fila["producto__sku"],
                "unidades": fila["unidades"],
                "ingresos": str(fila["ingresos"]),
            }
            for fila in mas_vendidos
        ],
        "productos_con_stock_bajo": stock_bajo,
        "umbral_stock_bajo": UMBRAL_STOCK_BAJO,
    }


def llamar_groq(mensajes):
    """Hace la petición a Groq y devuelve el texto de la respuesta."""
    api_key = os.getenv("GROQ_API_KEY")
    if not api_key:
        raise ErrorIA("La IA no está configurada en el servidor.", 503)

    cuerpo = json.dumps(
        {
            "model": os.getenv("GROQ_MODEL", MODELO_POR_DEFECTO),
            "messages": mensajes,
            "temperature": 0.2,
            "max_completion_tokens": 2000,
        }
    ).encode("utf-8")
    peticion = request.Request(
        GROQ_URL,
        data=cuerpo,
        method="POST",
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "User-Agent": "punto-norte-market/1.0",
        },
    )

    try:
        with request.urlopen(peticion, timeout=TIMEOUT_SEGUNDOS) as respuesta:
            datos = json.loads(respuesta.read().decode("utf-8"))
    except error.HTTPError as exc:
        logger.warning("Groq respondió con HTTP %s", exc.code)
        if exc.code == 429:
            raise ErrorIA(
                "Se alcanzó el límite de uso de la IA. Intenta de nuevo en unos minutos.", 429
            )
        if exc.code in (401, 403):
            raise ErrorIA("El servidor no pudo autenticarse con el servicio de IA.", 502)
        raise ErrorIA("El servicio de IA no pudo procesar la solicitud.", 502)
    except (socket.timeout, TimeoutError):
        raise ErrorIA("La IA tardó demasiado en responder. Intenta nuevamente.", 504)
    except error.URLError as exc:
        if isinstance(exc.reason, (socket.timeout, TimeoutError)):
            raise ErrorIA("La IA tardó demasiado en responder. Intenta nuevamente.", 504)
        raise ErrorIA("No se pudo conectar con el servicio de IA.", 502)
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise ErrorIA("El servicio de IA devolvió una respuesta ilegible.", 502)

    try:
        return datos["choices"][0]["message"]["content"] or ""
    except (KeyError, IndexError, TypeError):
        raise ErrorIA("El servicio de IA devolvió una respuesta inesperada.", 502)


def validar_respuesta(texto):
    """Convierte el texto de la IA en datos seguros, o lanza ErrorIA si no sirve."""
    texto = re.sub(r"^```(?:json)?|```$", "", (texto or "").strip(), flags=re.MULTILINE).strip()
    inicio, fin = texto.find("{"), texto.rfind("}")
    if inicio == -1 or fin <= inicio:
        raise ErrorIA("La IA devolvió una respuesta que no se pudo interpretar.", 502)
    try:
        datos = json.loads(texto[inicio : fin + 1])
    except json.JSONDecodeError:
        raise ErrorIA("La IA devolvió una respuesta que no se pudo interpretar.", 502)

    resumen = datos.get("resumen") if isinstance(datos, dict) else None
    if not isinstance(resumen, str) or not resumen.strip():
        raise ErrorIA("La IA no entregó un resumen válido.", 502)

    productos = {p.nombre.lower(): p.id for p in Producto.objects.only("id", "nombre")}
    recomendaciones = []
    crudas = datos.get("recomendaciones")
    for item in (crudas if isinstance(crudas, list) else [])[:5]:
        if not isinstance(item, dict):
            continue
        accion = item.get("accion")
        if not isinstance(accion, str) or not accion.strip():
            continue
        nombre = item.get("producto") if isinstance(item.get("producto"), str) else None
        prioridad = str(item.get("prioridad", "media")).lower()
        recomendaciones.append(
            {
                "producto": nombre[:120] if nombre else None,
                # Se vincula con el producto real si el nombre existe en la base de datos
                "producto_id": productos.get(nombre.lower()) if nombre else None,
                "accion": accion.strip()[:300],
                "prioridad": prioridad if prioridad in PRIORIDADES else "media",
            }
        )
    return {"resumen": resumen.strip()[:1500], "recomendaciones": recomendaciones}


def generar_informe(usuario):
    """Flujo completo: datos reales -> IA -> validación -> se guarda el informe."""
    datos = armar_datos_tienda()
    mensajes = [
        {"role": "system", "content": INSTRUCCIONES},
        {
            "role": "user",
            "content": "Datos reales de la tienda:\n" + json.dumps(datos, ensure_ascii=False),
        },
    ]
    resultado = validar_respuesta(llamar_groq(mensajes))
    return InformeIA.objects.create(
        creado_por=usuario,
        modelo=os.getenv("GROQ_MODEL", MODELO_POR_DEFECTO),
        periodo_dias=DIAS_ANALISIS,
        datos_base=datos,
        **resultado,
    )
