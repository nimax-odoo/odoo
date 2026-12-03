# -*- coding: utf-8 -*-
##############################################################################
# For copyright and license notices, see __manifest__.py file in root directory
##############################################################################
from odoo.exceptions import UserError
from datetime import date, timedelta
import logging
import uuid
from odoo import api, fields, models, _


_logger = logging.getLogger(__name__)

class AsResUsers(models.Model):
    """
    Extensión del modelo res.users para agregar funcionalidad de API key.
    """
    _inherit = 'res.users'

    as_api_key = fields.Char(
        string='Clave API de Stock',
        copy=False,
        help='Clave para autenticación en la API de Stock'
    )
    
    as_api_enabled = fields.Boolean(
        string='API de Stock Habilitada',
        default=False,
        help='Indica si el usuario tiene acceso a la API de Stock'
    )
    
    as_api_key_display = fields.Char(
        string='Clave API (para copiar)',
        compute='_as_compute_api_key_display',
        help='Campo para mostrar y copiar la clave API'
    )
    
    as_stock_percentaje = fields.Float(
        string='Porcentaje de Stock a Mostrar',
        default=1.0,
        help='Porcentaje del stock real que se mostrará en la API. Si es 0.8, se mostrará el 80% del stock real. Si está vacío o es 1, se mostrará el 100%.',
        related='partner_id.as_stock_percentaje',
        readonly=False,
        store=False,
    )
    
    as_pricelist = fields.Many2one(
        comodel_name='product.pricelist',
        string='Lista de precios',
        related='partner_id.property_product_pricelist',
        readonly=False,
        store=False,
    )
    
    as_partner_id = fields.Many2one(
        comodel_name='res.partner',
        string="Cliente Predeterminado",
        help='Cliente que se utilizará por defecto en las consultas de la API de Stock con precios. '
             'Si se especifica, no será necesario incluir el parámetro partner_id en las llamadas a la API.',
        related='partner_id.as_partner_id',
        readonly=False,
        store=False,
    )
    
    as_warehouse_ids = fields.Many2many(
        'stock.warehouse',
        string='Almacenes Visibles en API',
        help='Almacenes cuyos productos se mostrarán en la API. Si no se selecciona ninguno, se mostrarán todos los almacenes.'
    )
    #Campos de API gestión de ventas cyberpuerta
    
    sd_cy_token = fields.Char(
        string='Token para Sincronizar',
        copy=False,
        help='Token proporcionado (solictado por Cyberpuerta) para sincronizar'
    )
    sd_cy_webhook_active = fields.Boolean(
        string='Activar envio de catálogo a Cliente',
        copy=False,
        help='Activar envio de catálogo a Cliente'
    )
    sd_cy_url = fields.Char(
        string='URL del sistema del cliente',
        copy=False,
        help='URL del sistema del cliente para enviar el catálogo'
    )
    sd_sync_lock_until = fields.Datetime(
        string='Fecha de Bloqueo de Sincronización',
        copy=False,
        help='Fecha hasta la cual se bloqueará la sincronización'
    )
    sd_sync_lock_until_cant = fields.Integer(
        string='Cantidad de Tiempo de Bloqueo',
        copy=False,
        help='Cantidad de tiempo para el bloqueo de sincronización'
    )
    sd_sync_lock_until_type  = fields.Selection(
        [('Minutos', 'Minutos'), ('Horas', 'Horas')],
        string='Tipo de Bloqueo de Sincronización',
        default='Horas',
    )
    
    _sql_constraints = [
        ('unique_token', 'unique(sd_cy_token)', 'El token debe ser único')
    ]

    def compute_price_api(self):
        for user in self:
            partner = user.partner_id
            self.env['sd.compute.product.price'].sudo().syn_partner_prices(partner.id, 'Usuario')
            
    def set_sync_lock(self):
        """
        Establece la fecha de bloqueo de sincronización para el usuario.
        Args:
            date (datetime): Fecha hasta la cual se bloqueará la sincronización.
        """
        self.ensure_one()
        
        self.sd_sync_lock_until = fields.Datetime.now()
        _logger.info("[set_sync_lock] Usuario %s bloqueado hasta %s",self.name,self.sd_sync_lock_until)
        
    def is_sync_locked(self):
        """
        Obtiene la fecha de desbloqueo de sincronización para el usuario.
        
        Returns:
            datetime: Fecha de desbloqueo de sincronización.
        """
        self.ensure_one()
        lock = False
        if self.sd_sync_lock_until_cant and self.sd_sync_lock_until_type and self.sd_sync_lock_until:
            if self.sd_sync_lock_until_type == 'Minutos':
                delta = timedelta(minutes=self.sd_sync_lock_until_cant)
            else:
                delta = timedelta(hours=self.sd_sync_lock_until_cant)
            date_until = self.sd_sync_lock_until + delta
            if fields.Datetime.now() < date_until:
                lock = True
        return lock

    def get_remaining_time(self):
        """
        Retorna el tiempo restante del bloqueo.
        """
        self.ensure_one()

        if not self.sd_sync_lock_until:
            return {
                'locked': False,
                'seconds': 0,
                'message': ''
            }

        if self.sd_sync_lock_until_type == 'Minutos':
            unlock_date = self.sd_sync_lock_until + timedelta(
                minutes=self.sd_sync_lock_until_cant
            )
        else:
            unlock_date = self.sd_sync_lock_until + timedelta(
                hours=self.sd_sync_lock_until_cant
            )

        remaining = unlock_date - fields.Datetime.now()

        if remaining.total_seconds() <= 0:
            return {
                'locked': False,
                'seconds': 0,
                'message': ''
            }

        total_seconds = int(remaining.total_seconds())

        hours = total_seconds // 3600
        minutes = (total_seconds % 3600) // 60
        seconds = total_seconds % 60

        parts = []
        parts.append("Debe esperar")
        if hours:
            parts.append(f"{hours} hora{'s' if hours != 1 else ''}")

        if minutes:
            parts.append(f"{minutes} minuto{'s' if minutes != 1 else ''}")

        if seconds or not parts:
            parts.append(f"{seconds} segundo{'s' if seconds != 1 else ''}")

        return {
            'locked': True,
            'seconds': total_seconds,
            'message': ", ".join(parts)
        }
    
    def _as_compute_api_key_display(self):
        """
        Calcula el valor del campo as_api_key_display.
        """
        for user in self:
            user.as_api_key_display = user.as_api_key

    def as_generate_api_key(self):
        """
        Genera una nueva clave API aleatoria para el usuario.
        
        Returns:
            dict: Acción para mostrar notificación
        """
        self.ensure_one()
        new_key = str(uuid.uuid4())
        self.as_api_key = new_key
        self.as_api_enabled = True
        _logger.info("[as_generate_api_key] Generada nueva clave API de Stock para el usuario %s", self.name)
        
        # Mostrar un mensaje con la clave generada
        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {
                'title': _('Clave API generada'),
                'message': _('Se ha generado una nueva clave API: %s. Puede copiarla desde el campo "Clave API (para copiar)".') % new_key,
                'sticky': True,
                'type': 'success',
            }
        }
        
    def as_clear_api_key(self):
        """
        Elimina la clave API del usuario y deshabilita el acceso a la API.
        
        Returns:
            dict: Acción para mostrar notificación
        """
        self.ensure_one()
        self.as_api_key = False
        self.as_api_enabled = False
        _logger.info("[as_clear_api_key] Eliminada clave API de Stock para el usuario %s", self.name)
        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {
                'title': _('Clave API eliminada'),
                'message': _('Se ha eliminado la clave API y deshabilitado el acceso a la API de Stock.'),
                'sticky': False,
                'type': 'success',
            }
        }
        
    def as_copy_api_key(self):
        """
        Copia la clave API al portapapeles.
        
        Returns:
            dict: Acción para mostrar notificación
        """
        self.ensure_one()
        if not self.as_api_key:
            return {
                'type': 'ir.actions.client',
                'tag': 'display_notification',
                'params': {
                    'title': _('Error'),
                    'message': _('No hay clave API para copiar. Genere una primero.'),
                    'sticky': False,
                    'type': 'warning',
                }
            }
            
        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {
                'title': _('Clave API copiada'),
                'message': _('La clave API ha sido copiada al portapapeles.'),
                'sticky': False,
                'type': 'success',
            }
        } 

class AsResPartner(models.Model):
    """
    Extensión del modelo res.partner para agregar funcionalidad de API key.
    """
    _inherit = 'res.partner'

    is_access_api = fields.Selection(
        [('on', 'Habilitado'), ('off', 'Deshabilitado'), ('parent', 'Principal')],
        string='Acceso API',
        default='off',compute="_compute_action_api"
    )
    is_access_ecommerce = fields.Selection(
        [('on', 'Habilitado'), ('off', 'Deshabilitado'), ('parent', 'Principal')],
        string='Acceso ecommerce',
        default='off', compute="_compute_action_api"
    )
    as_stock_percentaje = fields.Float(
        string='Porcentaje de Stock',
        help='Porcentaje de stock que se utilizará por defecto en la API de Stock. Si se deja vacío, se usará el porcentaje del cliente.'
    )
    as_partner_id = fields.Many2one(
        comodel_name='res.partner',
        string="Cliente Predeterminado",
        help='Cliente que se utilizará por defecto en las consultas de la API de Stock con precios. '
             'Si se especifica, no será necesario incluir el parámetro partner_id en las llamadas a la API.',
    )
    user_api_ecommerce_ids = fields.One2many(
        comodel_name='res.users',
        inverse_name='as_partner_id',
        string='Usuarios',
    )
    as_pricelist_conflict = fields.Boolean(
        string='Conflicto de listas de precios',
        compute='_compute_as_pricelist_conflict',
        store=False,
        groups='base.group_system,sales_team.group_sale_manager',
        search='_search_as_pricelist_conflict',
    )

    as_pricelist_conflict_detail = fields.Text(
        string='Detalle de inconsistencias',
        compute='_compute_as_pricelist_conflict',
        store=False,
        groups='base.group_system,sales_team.group_sale_manager',
    )

    def _as_get_pricelist_queue_snapshot(self):
        """
        Obtiene la configuracion de listas de precios
        de los clientes NIMAX en todas las companias.
        """
        Price = self.env['sd.compute.product.price'].sudo()

        users = Price.get_users_ids(False)

        eligible_ids = set(
            users.mapped('as_partner_id').ids
        )

        companies = self.env['res.company'].sudo().search([])

        groups = {}

        for partner in self.sudo():

            main_partner = partner._as_get_api_main_partner()

            if main_partner.id not in eligible_ids:
                continue

            members = partner._as_get_api_sync_partners()

            if main_partner.id in groups:
                groups[main_partner.id] |= members
            else:
                groups[main_partner.id] = members

        snapshot = {}

        for partner_id, members in groups.items():

            values = set()

            for company in companies:

                company_members = members.with_company(
                    company
                ).with_context(
                    allowed_company_ids=[company.id]
                )

                for member in company_members:

                    values.add((
                        company.id,
                        member.id,
                        member.property_product_pricelist.id or False,
                    ))

            snapshot[partner_id] = values

        return snapshot

    def _as_enqueue_pricelist_changes(self, before):
        """
        Genera una unica solicitud por cliente
        cuando cambia su configuracion de precios.
        """
        if not before:
            return

        Queue = self.env['sd.compute.price.queue'].sudo()

        after = self._as_get_pricelist_queue_snapshot()

        for partner_id, old_values in before.items():

            new_values = after.get(partner_id)

            if new_values is None:
                continue

            if old_values == new_values:
                continue

            partner = self.env['res.partner'].sudo().browse(
                partner_id
            )

            Queue._enqueue(
                partner_id=partner.id,
                source_model='res.partner',
                source_id=partner.id,
                source_name=partner.display_name,
                reason='Modificacion de lista de precios del cliente',
                changed_fields=['property_product_pricelist'],
                priority=100,
            )

            _logger.info(
                "NIMAX QUEUE | Cambio de lista de precios | "
                "Cliente=%s | ID=%s",
                partner.name,
                partner.id,
            )

    @api.model
    def _search_as_pricelist_conflict(self, operator, value):
        """
        Permite buscar contactos con inconsistencias
        de listas de precios entre compañías.
        """

        if operator == '=':
            expected = {bool(value)}

        elif operator == '!=':
            expected = {not bool(value)}

        elif operator == 'in':
            expected = set(value)

        elif operator == 'not in':
            expected = {True, False} - set(value)

        else:
            return NotImplemented

        if expected == {True, False}:
            return []

        if not expected:
            return [('id', 'in', [])]

        Partner = self.sudo().with_context(active_test=False)
        Users = Partner.env['res.users']

        # Obtener únicamente usuarios vinculados
        # a clientes de la gestión NIMAX.
        users = Users.search([
            ('partner_id.as_partner_id', '!=', False),
        ])

        main_partners = users.mapped(
            'partner_id.as_partner_id'
        )

        linked_partners = Partner.search([
            ('as_partner_id', '!=', False),
        ])

        candidates = (
            main_partners | linked_partners
        )

        conflict_ids = []

        for partner in candidates:

            conflict, details = (
                partner._as_get_pricelist_conflict_data()
            )

            if conflict:
                conflict_ids.append(partner.id)

        if True in expected:
            return [('id', 'in', conflict_ids)]

        return [('id', 'not in', conflict_ids)]
    
    def _as_get_pricelist_conflict_data(self):
        """
        Verifica las listas de precios del cliente principal
        y sus contactos asociados en todas las compañías.
        """
        self.ensure_one()

        partner = self.sudo()

        companies = self.env['res.company'].sudo().search([])

        members = partner._as_get_api_sync_partners()

        # No evaluar contactos ajenos a la gestión NIMAX.
        if not partner.as_partner_id and len(members) <= 1:
            return False, []

        pricelist_ids = set()
        details = []
        invalid_pricelist = False

        for company in companies:

            company_members = members.with_company(
                company
            ).with_context(
                allowed_company_ids=[company.id]
            )

            details.append(company.name.upper())

            for member in company_members:

                pricelist = member.property_product_pricelist

                pricelist_ids.add(pricelist.id or False)

                if not pricelist:
                    invalid_pricelist = True

                elif not pricelist.active:
                    invalid_pricelist = True

                elif (
                    pricelist.company_id
                    and len(companies) > 1
                ):
                    invalid_pricelist = True

                if pricelist:
                    description = (
                        f'{pricelist.name} '
                        f'({pricelist.currency_id.name}) '
                        f'[ID: {pricelist.id}]'
                    )

                    if not pricelist.active:
                        description += ' - Archivada'

                else:
                    description = 'Sin lista de precios'

                details.append(
                    f'  {member.name}: {description}'
                )

            details.append('')

        conflict = (
            len(pricelist_ids) > 1
            or invalid_pricelist
        )

        return conflict, details


    @api.depends(
        'property_product_pricelist',
        'as_partner_id',
        'as_partner_id.property_product_pricelist',
    )
    @api.depends_context('company', 'uid')
    def _compute_as_pricelist_conflict(self):

        companies = self.env['res.company'].sudo().search([])

        can_see_details = (
            self.env.su
            or set(companies.ids).issubset(
                self.env.user.company_ids.ids
            )
        )

        for partner in self:

            conflict, details = (
                partner._as_get_pricelist_conflict_data()
            )

            partner.as_pricelist_conflict = conflict

            partner.as_pricelist_conflict_detail = False

            if conflict:

                if can_see_details:

                    partner.as_pricelist_conflict_detail = (
                        '\\n'.join(details)
                    )

                else:

                    partner.as_pricelist_conflict_detail = _(
                        "Existen inconsistencias en las listas "
                        "de precios entre compañías. "
                        "Contacte con el administrador."
                    )
    def _as_get_root_partner(self):
        self.ensure_one()

        partner = self

        while partner.parent_id:
            partner = partner.parent_id

        return partner


    @api.depends('parent_id', 'as_partner_id')
    def _compute_user_api_ecommerce_ids(self):

        Users = self.env['res.users']

        for partner in self:

            parent = partner._as_get_root_partner()

            partner.user_api_ecommerce_ids = Users.search([
                ('partner_id.as_partner_id', '=', parent.id),
            ])


    def _inverse_user_api_ecommerce_ids(self):

        Users = self.env['res.users']

        for partner in self:

            parent = partner._as_get_root_partner()

            current_users = Users.search([
                ('partner_id.as_partner_id', '=', parent.id),
            ])

            selected_users = partner.user_api_ecommerce_ids

            users_to_add = selected_users - current_users
            users_to_remove = current_users - selected_users

            if users_to_add:
                users_to_add.write({
                    'as_partner_id': parent.id,
                })

            if users_to_remove:
                users_to_remove.write({
                    'as_partner_id': False,
                })

            family = parent._as_get_partner_family()

            family.invalidate_recordset([
                'user_api_ecommerce_ids',
            ])

            
    def _compute_action_api(self):
        for partner in self:
            user = self.env['res.users'].sudo().search([('partner_id','=',partner.id)])
            partner.is_access_api= 'off'
            partner.is_access_ecommerce = 'off'
            if user:
                partner.is_access_ecommerce = 'on'
                if user.as_api_enabled:
                    partner.is_access_api= 'on'
            user = self.env['res.users'].sudo().search([('as_partner_id','=',partner.id)])
            if user:
                partner.is_access_ecommerce = 'parent'
                partner.is_access_api = 'parent'

    def compute_price_api(self):
        for partner in self:
            porcentaje = partner.as_stock_percentaje
            pricelist = partner.property_product_pricelist
            companies = self.env['res.company'].sudo().search([])
            for company in companies:
                if partner.parent_id:
                    partner.parent_id.sudo().with_company(company).as_stock_percentaje = porcentaje
                    partner.parent_id.sudo().with_company(company).property_product_pricelist = pricelist
                for child in partner.child_ids:
                    child.sudo().with_company(company).as_stock_percentaje = porcentaje
                    child.sudo().with_company(company).property_product_pricelist = pricelist
                for partner_user in partner.user_api_ecommerce_ids:
                    partner_user.sudo().with_company(company).as_stock_percentaje = porcentaje
                    partner_user.sudo().with_company(company).property_product_pricelist = pricelist
                if len(partner.user_api_ecommerce_ids) > 0:
                    partner = partner.user_api_ecommerce_ids[0].partner_id
            self.env['sd.compute.product.price'].sudo().syn_partner_prices(partner.id, 'Contacto')

    # Campos que deben mantenerse sincronizados.
    _AS_SYNC_FIELDS = (
        'as_stock_percentaje',
        'property_product_pricelist',
    )


    def _as_get_api_main_partner(self):
        """
        Obtiene el cliente principal de la API.

        Si el contacto tiene un cliente predeterminado,
        utiliza ese cliente. De lo contrario, utiliza
        el propio contacto.
        """
        self.ensure_one()

        return self.as_partner_id or self


    def _as_get_api_sync_partners(self):
        """
        Obtiene el cliente principal y todos los contactos
        asociados a sus usuarios API/ecommerce.
        """
        self.ensure_one()

        main_partner = self._as_get_api_main_partner()

        users = self.env['res.users'].sudo().with_context(
            active_test=False
        ).search([
            ('partner_id.as_partner_id', '=', main_partner.id),
        ])

        return (
            main_partner | users.mapped('partner_id') | self
        )


    def _as_get_api_sync_values(self):
        """
        Obtiene los valores actuales de configuración API.
        """
        self.ensure_one()

        return {
            'as_stock_percentaje': self.as_stock_percentaje,
            'property_product_pricelist': (
                self.property_product_pricelist.id or False
            ),
        }

    def _as_inherit_api_configuration(self):
        """
        Hereda la configuración comercial del cliente
        predeterminado en todas las compañías.
        """
        companies = self.env['res.company'].sudo().search([])

        for partner in self:

            main_partner = partner.as_partner_id

            if not main_partner:
                continue

            pricelist_ids = set()

            for company in companies:

                main = main_partner.with_company(company).with_context(
                    allowed_company_ids=[company.id]
                )

                pricelist_ids.add(
                    main.property_product_pricelist.id or False
                )

            if len(pricelist_ids) != 1 or False in pricelist_ids:

                raise UserError(_(
                    "El cliente %s tiene listas de precios diferentes "
                    "entre compañías. Debe unificar su configuración "
                    "antes de asociar nuevos usuarios."
                ) % main_partner.display_name)

            pricelist = self.env['product.pricelist'].sudo().browse(
                next(iter(pricelist_ids))
            ).exists()

            if (
                not pricelist
                or not pricelist.active
                or (pricelist.company_id and len(companies) > 1)
            ):
                raise UserError(_(
                    "El cliente debe tener una lista activa "
                    "y compatible con todas las compañías."
                ))

            partner.with_context(
                as_skip_partner_sync=True
            ).write({
                'as_stock_percentaje': main_partner.as_stock_percentaje,
            })

            for company in companies:

                member = partner.with_company(company).with_context(
                    allowed_company_ids=[company.id],
                    as_skip_partner_sync=True,
                )

                if member.property_product_pricelist.id != pricelist.id:

                    member.write({
                        'property_product_pricelist': pricelist.id,
                    })

    def _as_sync_api_partners(self, sync_vals):
        """
        Sincroniza la configuración del cliente principal
        y sus contactos API/ecommerce.

        La lista de precios debe ser la misma en todas
        las compañías de NIMAX.
        """
        if not sync_vals:
            return

        companies = self.env['res.company'].sudo().search([])

        processed_ids = set()

        for partner in self:

            main_partner = partner._as_get_api_main_partner()

            if main_partner.id in processed_ids:
                continue

            processed_ids.add(main_partner.id)

            partners = partner._as_get_api_sync_partners()

            # Verificar si pertenece a la gestión API/ecommerce.
            is_managed = bool(
                partner.as_partner_id
                or self.env['res.users'].sudo().search_count([
                    ('partner_id.as_partner_id', '=', main_partner.id),
                ], limit=1)
            )

            # 1. Sincronizar los campos que no son
            # dependientes de la compañía.
            common_vals = {
                field_name: value
                for field_name, value in sync_vals.items()
                if field_name != 'property_product_pricelist'
            }

            if common_vals:

                partners_to_update = partners.filtered(
                    lambda p: any(
                        p[field_name] != value
                        for field_name, value in common_vals.items()
                    )
                )

                if partners_to_update:

                    partners_to_update.with_context(
                        as_skip_partner_sync=True
                    ).write(common_vals)

            # 2. Sincronización de listas de precios.
            if 'property_product_pricelist' not in sync_vals:
                continue

            pricelist_id = sync_vals['property_product_pricelist']

            # No modificar la configuración multicompañía
            # de contactos ajenos a la gestión NIMAX.
            if not is_managed:
                continue

            pricelist = self.env['product.pricelist'].sudo().browse(
                pricelist_id
            ).exists()

            if not pricelist or not pricelist.active:

                raise UserError(_(
                    "Debe seleccionar una lista de precios activa."
                ))

            if pricelist.company_id and len(companies) > 1:

                raise UserError(_(
                    "La lista de precios debe estar compartida "
                    "entre todas las compañías."
                ))

            # 3. Aplicar exactamente la misma lista en
            # todas las compañías.
            for company in companies:

                company_partners = partners.with_company(
                    company
                ).with_context(
                    allowed_company_ids=[company.id],
                    as_skip_partner_sync=True,
                )

                partners_to_update = company_partners.filtered(
                    lambda p:
                    p.property_product_pricelist.id != pricelist.id
                )

                if partners_to_update:

                    partners_to_update.write({
                        'property_product_pricelist': pricelist.id,
                    })

                    _logger.info(
                        "NIMAX SYNC | Cliente=%s | Empresa=%s | "
                        "Lista=%s | Contactos=%s",
                        main_partner.id,
                        company.name,
                        pricelist.display_name,
                        partners_to_update.ids,
                    )


    @api.model_create_multi
    def create(self, vals_list):

        partners = super().create(vals_list)

        if self.env.context.get('as_skip_partner_sync'):
            return partners

        partners._as_inherit_api_configuration()

        return partners


    def write(self, vals):

        before = {}

        Price = self.env['sd.compute.product.price'].sudo()

        generate_queue = (
            'property_product_pricelist' in vals
            and not vals.get('as_partner_id')
            and not self.env.context.get('as_skip_partner_sync')
            and not self.env.context.get(
                'as_skip_nimax_partner_queue'
            )
            and Price._nimax_queue_enabled()
        )

        # 1. Obtener la configuracion original.
        if generate_queue:

            before = self._as_get_pricelist_queue_snapshot()

        # 2. Guardar los cambios.
        res = super().write(vals)

        # Evitar recursividad.
        if self.env.context.get('as_skip_partner_sync'):
            return res

        # 3. Heredar configuracion al asociar un cliente.
        if 'as_partner_id' in vals and vals.get('as_partner_id'):

            self._as_inherit_api_configuration()

            return res

        # 4. Obtener campos que deben sincronizarse.
        sync_vals = {
            field_name: vals[field_name]
            for field_name in self._AS_SYNC_FIELDS
            if field_name in vals
        }

        # 5. Sincronizar contactos y companias.
        if sync_vals:

            self._as_sync_api_partners(sync_vals)

        # 6. Generar solicitud despues de sincronizar.
        if generate_queue and before:

            self._as_enqueue_pricelist_changes(before)

        return res
