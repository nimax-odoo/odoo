# -*- coding: utf-8 -*-

import logging
from datetime import date

from odoo import api, fields, models, _
from odoo import models

_logger = logging.getLogger(__name__)


class ProductProduct(models.Model):
    _inherit = 'product.product'


    def compute_nimax_prices_batch(
        self, partner, pricelist, promos_disponibles
    ):
        """
        Calcula precios NIMAX para varios productos.

        Retorna:
            {
                product_id: {
                    'precio': 150.00,
                    'promo': False
                }
            }

        No crea ni modifica registros.

        Modo normal:
            Conserva el comportamiento original.

        Modo estricto:
            Propaga los errores al procesador de la cola
            para permitir el rollback y los reintentos.
        """

        strict = self.env.context.get(
            'nimax_strict_calculation', False
        )

        partner.ensure_one()
        pricelist.ensure_one()

        if not self:
            return {}

        Product = self.env['product.product'].sudo()
        company = self.env.company
        today = fields.Date.context_today(self)
        Program = self.env['coupon.program'].sudo()

        # ==================================================
        # 1. PREPARAR PARAMETROS COMERCIALES POR CATEGORIA
        # ==================================================

        parametros = {}

        for param in partner.tf_vendor_parameter_ids:
            if param.category_id:
                parametros[param.category_id.id] = param

        # ==================================================
        # 2. SELECCIONAR PRIMERA VARIANTE DE CADA PLANTILLA
        # ==================================================

        variantes = Product.search([
            (
                'product_tmpl_id',
                'in',
                self.mapped('product_tmpl_id').ids
            )
        ])

        primeras = {}

        for variante in variantes:
            primeras.setdefault(
                variante.product_tmpl_id.id,
                variante
            )

        productos = Product.browse([
            p.id for p in primeras.values()
        ])

        # ==================================================
        # 3. PREPARAR RESULTADOS
        # ==================================================

        precios_base = {}
        sin_promocion = []
        precios_finales = {}
        promos_aplicadas = {}

        # ==================================================
        # 4. EVALUAR PROMOCIONES
        # ==================================================

        for product in productos:

            promos_aplicadas[product.id] = False

            param = parametros.get(
                product.categ_id.id
            )

            if not param:
                precios_finales[product.id] = 0.0
                continue

            try:

                promo = Program.search_promo(
                    product,
                    partner.id,
                    promos_disponibles
                )

                if promo and promo[0]:

                    # Precio definido por promocion.
                    precios_finales[product.id] = (
                        promo[1] or 0.0
                    )

                    promocion = promo[0]

                    promos_aplicadas[product.id] = (
                        promocion.id
                        if hasattr(promocion, 'id')
                        else promocion
                    )

                else:
                    sin_promocion.append(product.id)

            except Exception:

                _logger.exception(
                    "Error promoción producto %s",
                    product.id
                )

                if strict:
                    raise

                precios_finales[product.id] = 0.0
                promos_aplicadas[product.id] = False

        # ==================================================
        # 5. CALCULAR REGLAS DE LISTA DE PRECIOS POR LOTE
        # ==================================================

        rules = {}

        productos_normales = Product.browse(
            sin_promocion
        )

        if productos_normales:

            try:

                rules = pricelist._compute_price_rule(
                    products=productos_normales,
                    quantity=1,
                    currency=pricelist.currency_id,
                    date=today
                )

            except Exception:

                if strict:

                    _logger.exception(
                        "NIMAX: Error calculando lista "
                        "de precios en lote. Lista: %s",
                        pricelist.id,
                    )

                    raise

                _logger.exception(
                    "Error calculando lista en lote; "
                    "usando cálculo individual de respaldo"
                )

                # Continúa el código original de respaldo.

                for product in productos_normales:

                    try:

                        rules.update(
                            pricelist._compute_price_rule(
                                products=product,
                                quantity=1,
                                currency=pricelist.currency_id,
                                uom=product.uom_id,
                                date=today
                            )
                        )

                    except Exception:

                        if strict:
                            raise

                        rules[product.id] = (
                            product.list_price,
                            False
                        )

        # ==================================================
        # 6. APLICAR FORMULA COMERCIAL NIMAX
        # ==================================================

        for product in productos_normales:

            try:

                param = parametros[
                    product.categ_id.id
                ]

                price_unit = rules.get(
                    product.id,
                    (product.list_price, False)
                )[0]

                if not price_unit:

                    precios_base[product.id] = 0.0
                    continue

                precios_base[product.id] = (
                    product.list_price
                    * (1 - param.partner_discount / 100)
                    * (param.cost_deal_import / 100)
                    * (product.tf_import_tax / 100)
                )

            except Exception:

                _logger.exception(
                    "Error fórmula NIMAX producto %s",
                    product.id
                )

                if strict:
                    raise

                precios_finales[product.id] = 0.0

        # ==================================================
        # 7. CONVERTIR MONEDA Y APLICAR UTILIDAD
        # ==================================================

        expected = (
            pricelist.expected_earning or 0.0
        )

        divisor = 1 - expected / 100

        for product in productos:

            # Los productos promocionados ya tienen precio.
            if product.id in precios_finales:
                continue

            try:

                base = precios_base.get(
                    product.id,
                    0.0
                )

                convertido = company.currency_id._convert(
                    base,
                    pricelist.currency_id,
                    company,
                    today
                )

                precios_finales[product.id] = (
                    convertido / divisor
                    if expected
                    else convertido
                )

            except Exception:

                _logger.exception(
                    "Error precio final producto %s",
                    product.id
                )

                if strict:
                    raise

                precios_finales[product.id] = 0.0

        # ==================================================
        # 8. RETORNAR PRECIO Y PROMOCION POR PRODUCTO
        # ==================================================

        resultado = {}

        for product in self:

            primera = primeras.get(
                product.product_tmpl_id.id
            )

            if primera:

                resultado[product.id] = {
                    'precio': precios_finales.get(
                        primera.id,
                        0.0
                    ),
                    'promo': promos_aplicadas.get(
                        primera.id,
                        False
                    )
                }

            else:

                resultado[product.id] = {
                    'precio': 0.0,
                    'promo': False
                }

        return resultado
