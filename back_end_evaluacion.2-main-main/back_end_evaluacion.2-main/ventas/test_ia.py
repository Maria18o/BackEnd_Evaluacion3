"""Pruebas de la integración con IA (Groq). La llamada externa se simula: no gasta cuota."""
import json
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import TestCase
from rest_framework.test import APIClient

from . import ia
from .models import Cliente, DetalleVenta, InformeIA, Producto, Venta

URL = "/api/informes-ia/generar/"

RESPUESTA_OK = json.dumps(
    {
        "resumen": "Las ventas van estables; el cuaderno es el producto estrella.",
        "recomendaciones": [
            {"producto": "Cuaderno", "accion": "Reponer stock pronto", "prioridad": "alta"},
            {"producto": "No existe", "accion": "Revisar catálogo", "prioridad": "rara"},
        ],
    }
)


class InformeIATest(TestCase):
    def setUp(self):
        cache.clear()  # el límite de uso se guarda en caché; cada prueba parte limpia
        self.usuario = User.objects.create_user("tester", password="clave-segura-123")
        self.cliente_api = APIClient()
        self.cliente_api.force_authenticate(self.usuario)
        self.producto = Producto.objects.create(nombre="Cuaderno", sku="CUA-001", precio=2500, stock=3)
        venta = Venta.objects.create(cliente=Cliente.objects.create(nombre="Ana"))
        DetalleVenta.objects.create(venta=venta, producto=self.producto, cantidad=2)

    @patch("ventas.ia.llamar_groq", return_value=RESPUESTA_OK)
    def test_exito_guarda_informe_vinculado_al_producto(self, _mock):
        respuesta = self.cliente_api.post(URL)
        self.assertEqual(respuesta.status_code, 201)
        self.assertEqual(InformeIA.objects.count(), 1)
        recs = respuesta.json()["recomendaciones"]
        self.assertEqual(recs[0]["producto_id"], self.producto.id)  # vinculado a entidad real
        self.assertIsNone(recs[1]["producto_id"])                   # nombre inventado: sin vínculo
        self.assertEqual(recs[1]["prioridad"], "media")             # prioridad inválida corregida

    @patch("ventas.ia.llamar_groq", return_value="esto no es JSON")
    def test_error_respuesta_invalida_no_guarda_nada(self, _mock):
        respuesta = self.cliente_api.post(URL)
        self.assertEqual(respuesta.status_code, 502)
        self.assertIn("detail", respuesta.json())
        self.assertEqual(InformeIA.objects.count(), 0)

    @patch("ventas.ia.llamar_groq", side_effect=ia.ErrorIA("Se alcanzó el límite de uso de la IA.", 429))
    def test_error_limite_de_uso(self, _mock):
        respuesta = self.cliente_api.post(URL)
        self.assertEqual(respuesta.status_code, 429)

    def test_error_sin_clave_configurada(self):
        with patch.dict("os.environ", {"GROQ_API_KEY": ""}):
            respuesta = self.cliente_api.post(URL)
        self.assertEqual(respuesta.status_code, 503)

    def test_error_sin_token_jwt(self):
        respuesta = APIClient().post(URL)
        self.assertEqual(respuesta.status_code, 401)

    @patch("ventas.ia.llamar_groq", return_value=RESPUESTA_OK)
    def test_error_limite_por_usuario_excedido(self, _mock):
        for _ in range(5):
            self.assertEqual(self.cliente_api.post(URL).status_code, 201)
        sexta = self.cliente_api.post(URL)
        self.assertEqual(sexta.status_code, 429)
        self.assertIn("demasiadas solicitudes", sexta.json()["detail"])
