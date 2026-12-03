# -*- coding: utf-8 -*-
from collections import defaultdict

from odoo import api, fields, models, _
from odoo.exceptions import ValidationError


class SdComputePriceQueue(models.Model):
    _name = 'sd.compute.price.queue'
    _description = 'NIMAX - Cola de recálculo de precios'
    _rec_name = 'scope_key'
    _order = 'priority desc, first_pending_at asc, id asc'

    scope_key = fields.Char(string='Clave única', required=True, readonly=True, index=True)
    scope = fields.Selection([
        ('product', 'Producto'), ('partner', 'Cliente'),
        ('pair', 'Producto y cliente'),
    ], string='Alcance', required=True, readonly=True, index=True)
    # SET NULL avoids blocking deletion of source records. Never interpret a
    # missing reference as a wildcard: scope and scope_key define the job.
    product_id = fields.Many2one('product.product', string='Producto', readonly=True,
                                index=True, ondelete='set null')
    partner_id = fields.Many2one('res.partner', string='Cliente', readonly=True,
                                index=True, ondelete='set null')
    state = fields.Selection([
        ('pending', 'Pendiente'), ('processing', 'Procesando'),
        ('done', 'Completado'), ('error', 'Error'),
    ], string='Estado', default='pending', required=True, readonly=True, index=True)
    priority = fields.Integer(string='Prioridad', default=10, required=True, readonly=True)
    requested_version = fields.Integer(string='Versión solicitada / solicitudes',
                                       default=1, required=True, readonly=True)
    processed_version = fields.Integer(string='Versión procesada', default=0,
                                       required=True, readonly=True)
    processing_version = fields.Integer(string='Versión en procesamiento', default=0,
                                         required=True, readonly=True)
    first_pending_at = fields.Datetime(string='Primera solicitud pendiente', readonly=True, index=True)
    last_requested_at = fields.Datetime(string='Última solicitud', readonly=True)
    last_requested_by = fields.Many2one('res.users', string='Último solicitante', readonly=True)
    last_error = fields.Text(string='Último error', readonly=True)
    event_ids = fields.One2many('sd.compute.price.queue.event', 'queue_id',
                               string='Historial de solicitudes', readonly=True)

    _scope_key_unique = models.Constraint('UNIQUE(scope_key)', 'La clave de recálculo debe ser única.')
    _version_valid = models.Constraint(
        'CHECK (requested_version >= 1 AND processed_version >= 0 '
        'AND processing_version >= 0 AND processed_version <= requested_version '
        'AND processing_version <= requested_version)', 'Las versiones de la cola no son válidas.')

    @api.model
    def _enqueue(self, *, product_id=None, partner_id=None, source_model=None,
                 source_id=None, source_name=None, reason=None, changed_fields=None,
                 priority=10):
        """Register a single scope and its audit event in the caller's transaction.

        No price computation, manual commit, or public RPC method. A missing
        product or partner is a wildcard ONLY when declared by the scope.
        Internal callers must supply the canonical NIMAX customer (as_partner_id).
        Stage 1 assumes a single shared pricing universe, not company-specific prices.
        """
        if not product_id and not partner_id:
            raise ValidationError(_('Indique al menos un producto o un cliente.'))
        if not reason or not str(reason).strip():
            raise ValidationError(_('Indique el motivo del recálculo.'))
        if priority not in (10, 50, 100):
            raise ValidationError(_('Prioridad inválida: use 10, 50 o 100.'))
        if product_id and not self.env['product.product'].sudo().browse(product_id).exists():
            raise ValidationError(_('El producto indicado no existe.'))
        if partner_id and not self.env['res.partner'].sudo().browse(partner_id).exists():
            raise ValidationError(_('El cliente indicado no existe.'))

        if product_id and partner_id:
            scope, scope_key = 'pair', f'PC:{product_id}:{partner_id}'
        elif product_id:
            scope, scope_key = 'product', f'P:{product_id}'
        else:
            scope, scope_key = 'partner', f'C:{partner_id}'

        actor_id = self.env.uid
        now = fields.Datetime.now()
        queue = self.sudo()
        queue.flush_model()
        # The UNIQUE constraint plus UPSERT serializes only competing enqueue
        # operations for this key. Do not hold this lock during price computation.
        self.env.cr.execute('''
            INSERT INTO sd_compute_price_queue AS q (
                scope_key, scope, product_id, partner_id, state, priority,
                requested_version, processed_version, processing_version,
                first_pending_at, last_requested_at, last_requested_by,
                create_uid, create_date, write_uid, write_date
            ) VALUES (
                %s, %s, %s, %s, 'pending', %s,
                1, 0, 0, %s, %s, %s, %s, %s, %s, %s
            )
            ON CONFLICT (scope_key) DO UPDATE SET
                requested_version = q.requested_version + 1,
                state = CASE WHEN q.state = 'processing' THEN 'processing'
                             ELSE 'pending' END,
                priority = CASE WHEN q.state IN ('done', 'error') THEN EXCLUDED.priority
                                ELSE GREATEST(q.priority, EXCLUDED.priority) END,
                first_pending_at = CASE
                    WHEN q.state IN ('done', 'error')
                        OR (q.state = 'processing' AND q.requested_version = q.processing_version)
                    THEN EXCLUDED.first_pending_at ELSE q.first_pending_at END,
                last_requested_at = GREATEST(q.last_requested_at, EXCLUDED.last_requested_at),
                last_requested_by = EXCLUDED.last_requested_by,
                last_error = NULL,
                write_uid = EXCLUDED.write_uid,
                write_date = EXCLUDED.write_date
            RETURNING id, requested_version
        ''', (scope_key, scope, product_id or None, partner_id or None, priority,
              now, now, actor_id, actor_id, now, actor_id, now))
        queue_id, version = self.env.cr.fetchone()
        job = queue.browse(queue_id)
        job.invalidate_recordset(flush=False)

        self.env['sd.compute.price.queue.event'].sudo().create({
            'queue_id': queue_id,
            'version': version,
            'requested_at': now,
            'requested_by': actor_id,
            'source_model': source_model or False,
            'source_id': source_id or 0,
            'source_name': source_name or False,
            'reason': str(reason),
            'changed_fields': ', '.join(sorted(set(changed_fields or []))),
            'priority': priority,
        })
        job.invalidate_recordset(['event_ids'], flush=False)
        return job


    def _build_scope_plan(self, *, product_ids, partner_ids):
        """Read-only preview. No job claiming, state updates or price writes.

        product_ids and partner_ids must describe the same pricing universe.
        Any unresolved scope blocks future execution until reviewed.
        """
        products = set(product_ids)
        partners = set(partner_ids)
        all_products = tuple(sorted(products))
        global_products = set()
        full_partners = set()
        pairs = defaultdict(set)
        snapshots = []
        unresolved = []
        raw_total = 0

        for job in self.browse(sorted(set(self.ids))):
            if (job.state != 'pending'
                    or job.requested_version <= job.processed_version):
                raise ValidationError('El plan requiere solicitudes pendientes vigentes.')

            p = job.product_id.id
            c = job.partner_id.id
            scope = job.scope

            if scope == 'product' and p in products:
                global_products.add(p)
                raw_total += len(partners)
            elif scope == 'partner' and c in partners:
                full_partners.add(c)
                raw_total += len(products)
            elif scope == 'pair' and p in products and c in partners:
                pairs[c].add(p)
                raw_total += 1
            else:
                unresolved.append({'queue_id': job.id, 'key': job.scope_key,
                                   'reason': 'Alcance ausente o fuera del universo elegible'})
                continue

            snapshots.append({'queue_id': job.id, 'key': job.scope_key,
                              'version': job.requested_version,
                              'priority': job.priority})

        # Group customers with exactly the same affected products. This does
        # not imply that their final prices are identical.
        grouped = defaultdict(list)
        for c in sorted(partners):
            if c in full_partners:
                selected = all_products
            else:
                selected = tuple(sorted(global_products | pairs.get(c, set())))
            if selected:
                grouped[selected].append(c)

        groups = []
        unique_total = 0
        for selected, customers in grouped.items():
            count = len(selected) * len(customers)
            unique_total += count
            groups.append({'product_ids': list(selected),
                           'partner_ids': customers,
                           'total': count})

        return {'jobs': snapshots, 'unresolved': unresolved,
                'groups': groups, 'raw_total': raw_total,
                'unique_total': unique_total,
                'avoided_total': raw_total - unique_total}

    def _iter_scope_batches(self, plan, *, max_pairs=200, max_products=200):
        """Preview bounded batches from a consolidated scope plan.

        This method performs no price writes, job claims or commits. The plan
        must have been produced by _build_scope_plan in the same universe.
        Grouping is for execution only, not for sharing a final price.
        """
        for value in (max_pairs, max_products):
            if type(value) is not int or value < 1:
                raise ValidationError('Los límites de lote deben ser enteros positivos.')
        if plan['unresolved']:
            raise ValidationError('El plan tiene solicitudes sin resolver.')
        if plan['jobs'] and not plan['unique_total']:
            raise ValidationError('El plan tiene solicitudes pero ninguna combinación elegible.')

        sequence = 0
        for group_index, group in enumerate(plan['groups'], 1):
            product_ids = group['product_ids']
            partner_ids = group['partner_ids']
            product_step = min(max_products, max_pairs)
            for offset in range(0, len(product_ids), product_step):
                products = product_ids[offset:offset + product_step]
                partner_step = max_pairs // len(products)
                for start in range(0, len(partner_ids), partner_step):
                    partners = partner_ids[start:start + partner_step]
                    sequence += 1
                    yield {
                        'sequence': sequence,
                        'group': group_index,
                        'product_ids': products,
                        'partner_ids': partners,
                        'total': len(products) * len(partners),
                    }

    @api.model
    def _nimax_normalize_records(self, model_name, value):
        Model = self.env[model_name].sudo()
        if value is None or value is False:
            return Model.browse([])
        if type(value) is int:
            ids = [value]
        elif getattr(value, '_name', None) == model_name:
            ids = value.ids
        elif isinstance(value, (list, tuple, set)):
            ids = sorted(value) if isinstance(value, set) else list(value)
        else:
            raise ValidationError('NIMAX: retorno inesperado para %s.' % model_name)
        if any(type(i) is not int or i <= 0 for i in ids):
            raise ValidationError('NIMAX: IDs inválidos para %s.' % model_name)
        return Model.browse(list(dict.fromkeys(ids))).exists()

    @api.model
    def _get_nimax_pricing_universe(self):
        """Preview only. Use the supplied NIMAX selectors without an API flag.

        Unlinked users and customers without any list are not eligible.
        If a customer has one valid list, choose the first user with that list.
        Distinct valid lists are a blocking commercial conflict for that scope.
        """
        Price = self.env['sd.compute.product.price'].sudo()
        products = self._nimax_normalize_records('product.product', Price.get_product_ids(False))
        users = self._nimax_normalize_records('res.users', Price.get_users_ids(False))
        by_partner = defaultdict(list)
        without_partner = []
        for user in users:
            if not user.as_partner_id:
                without_partner.append(user.id)
                continue
            by_partner[user.as_partner_id.id].append(user)

        issues, warnings, without_pricelist = [], [], []
        user_by_partner, pricelist_by_partner = {}, {}
        valid_users_total = 0
        for partner_id, customer_users in sorted(by_partner.items()):
            valid = [(u.id, u.as_pricelist.id) for u in customer_users if u.as_pricelist]
            missing = [u.id for u in customer_users if not u.as_pricelist]
            valid_users_total += len(valid)
            lists = sorted({pl for _, pl in valid})
            detail = {'partner_id': partner_id, 'user_ids': [u.id for u in customer_users],
                      'pricelist_ids': lists, 'users_without_pricelist': missing}
            if not lists:
                without_pricelist.append(partner_id)
                warnings.append(dict(detail, reason='no_pricelist'))
                continue
            if len(lists) > 1:
                issues.append(dict(detail, reason='different_pricelists'))
                continue
            if missing:
                warnings.append(dict(detail, reason='some_users_without_pricelist'))
            user_by_partner[partner_id] = valid[0][0]
            pricelist_by_partner[partner_id] = lists[0]

        return {
            'company_id': self.env.company.id,
            'product_ids': sorted(set(products.ids)),
            'partner_ids': sorted(user_by_partner),
            'user_by_partner': user_by_partner,
            'pricelist_by_partner': pricelist_by_partner,
            'users_total': len(users),
            'valid_users_total': valid_users_total,
            'partners_total': len(by_partner),
            'users_without_partner': sorted(without_partner),
            'partners_without_pricelist': without_pricelist,
            'issues': issues,
            'warnings': warnings,
        }

    def _build_nimax_scope_plan(self, universe=None):
        """Reject relevant conflicts before calling the generic planner.

        A product-wide request covers all otherwise eligible customers, so
        it cannot silently omit a customer with conflicting valid lists.
        No queue state is changed. An explicitly requested ineligible customer
        remains unresolved in the generic planner.
        """
        if universe is None:
            universe = self._get_nimax_pricing_universe()
        if universe['company_id'] != self.env.company.id:
            raise ValidationError('NIMAX: el universo pertenece a otra compañía.')
        conflict_ids = {i['partner_id'] for i in universe['issues']}
        affected_conflicts = set()
        for job in self:
            if job.scope == 'product':
                affected_conflicts.update(conflict_ids)
            elif job.partner_id.id in conflict_ids:
                affected_conflicts.add(job.partner_id.id)
        if affected_conflicts:
            raise ValidationError('NIMAX: listas de precios contradictorias para clientes: %s.' %
                                  ', '.join(map(str, sorted(affected_conflicts))))
        return self._build_scope_plan(product_ids=universe['product_ids'],
                                      partner_ids=universe['partner_ids'])

    @api.model
    def _prepare_nimax_batch_records(self, batch, universe):
        """Resolve exact recordsets in the current transaction; no price writes.

        The worker must obtain a fresh universe in its own transaction before
        executing a persisted batch, and reconcile changed eligibility.
        """
        if universe['company_id'] != self.env.company.id:
            raise ValidationError('NIMAX: el universo pertenece a otra compañía.')
        pids, cids = batch['product_ids'], batch['partner_ids']
        if (not pids or not cids or len(set(pids)) != len(pids)
                or len(set(cids)) != len(cids)
                or batch['total'] != len(pids) * len(cids)):
            raise ValidationError('NIMAX: lote vacío o inconsistente.')
        if not set(pids).issubset(universe['product_ids']):
            raise ValidationError('NIMAX: producto fuera del universo elegible.')
        mapping = universe['user_by_partner']
        if not set(cids).issubset(mapping):
            raise ValidationError('NIMAX: cliente fuera del universo elegible.')
        products = self.env['product.product'].sudo().browse(pids).exists()
        users = self.env['res.users'].sudo().browse([mapping[c] for c in cids]).exists()
        if set(products.ids) != set(pids) or len(users) != len(cids):
            raise ValidationError('NIMAX: referencias desaparecidas desde la planificación.')
        if any(not p.active or not p.is_storable for p in products):
            raise ValidationError('NIMAX: cambió la elegibilidad de los productos.')
        for partner_id, user in zip(cids, users):
            if (not user.active or user.as_partner_id.id != partner_id
                    or user.as_pricelist.id != universe['pricelist_by_partner'][partner_id]):
                raise ValidationError('NIMAX: cambiaron las asociaciones del cliente %s.' % partner_id)
        return products, users

    def _create_nimax_run_preview(self, *, max_pairs=200, max_products=200):
        """Persist a diagnostic snapshot, never claim or process jobs.

        Call only in the caller's transaction. Do not execute old previews:
        a future worker must rebuild/claim a fresh plan and validate versions.
        """
        if not self:
            raise ValidationError(_('Seleccione solicitudes pendientes.'))
        if any(type(n) is not int or n < 1 or n > 200 for n in (max_pairs, max_products)):
            raise ValidationError(_('Los límites de esta etapa deben estar entre 1 y 200.'))
        actor_id = self.env.uid
        jobs = self.sudo().exists()
        if set(jobs.ids) != set(self.ids):
            raise ValidationError(_('Una solicitud ya no existe.'))
        universe = jobs._get_nimax_pricing_universe()
        product_ids = set(universe['product_ids'])
        eligible = set(universe['partner_ids'])
        # No-list customers are also reported if covered by the request.
        issues = {i['partner_id']: i for i in universe['issues']}
        issues.update({i['partner_id']: i for i in universe['warnings'] if i['reason'] == 'no_pricelist'})
        blocked = {}
        valid_jobs = jobs.browse([])
        snapshots = []
        for job in jobs.sorted('id'):
            if job.state != 'pending' or job.requested_version <= job.processed_version:
                raise ValidationError(_('Solo se permiten solicitudes pendientes vigentes: %s') % job.scope_key)
            p, c = job.product_id.id, job.partner_id.id
            scope = job.scope
            if scope not in ('product', 'partner', 'pair'):
                raise ValidationError(_('Alcance desconocido: %s') % job.scope_key)
            if scope in ('product', 'pair') and p not in product_ids:
                raise ValidationError(_('Producto fuera del universo: %s') % job.scope_key)
            if scope in ('partner', 'pair') and c not in eligible and c not in issues:
                raise ValidationError(_('Cliente fuera del universo: %s') % job.scope_key)
            snap = dict(queue_id=job.id, key=job.scope_key, version=job.requested_version,
                        priority=job.priority, scope=scope, product_id=p or None, partner_id=c or None)
            snapshots.append(snap)
            affected = issues.keys() if scope == 'product' else ([c] if c in issues else [])
            for cid in affected:
                item = blocked.setdefault(cid, {'detail': issues[cid], 'all_products': False,
                                                'products': set(), 'jobs': []})
                if scope == 'partner':
                    item['all_products'] = True
                else:
                    item['products'].add(p)
                item['jobs'].append(snap)
            if (scope == 'product' and eligible) or (scope != 'product' and c in eligible):
                valid_jobs |= job
        plan = valid_jobs._build_scope_plan(product_ids=sorted(product_ids), partner_ids=sorted(eligible))
        if plan['unresolved']:
            raise ValidationError(_('Existen alcances sin resolver: %s') % plan['unresolved'])
        batches = list(valid_jobs._iter_scope_batches(plan, max_pairs=max_pairs, max_products=max_products))
        if sum(b['total'] for b in batches) != plan['unique_total']:
            raise ValidationError(_('El total de los lotes no coincide con el plan.'))
        if not batches and not blocked:
            raise ValidationError(_('No existen combinaciones elegibles ni bloqueadas.'))
        blocked_snapshot, blocked_text = [], []
        for cid, item in sorted(blocked.items()):
            ids = sorted(product_ids if item['all_products'] else item['products'])
            detail = dict(item['detail'], product_ids=ids, total=len(ids), jobs=item['jobs'])
            blocked_snapshot.append(detail)
            partner = self.env['res.partner'].sudo().browse(cid)
            lists = self.env['product.pricelist'].sudo().browse(detail['pricelist_ids']).exists()
            reason = 'Listas contradictorias' if detail['reason'] == 'different_pricelists' else 'Sin lista de precios'
            blocked_text.append('%s [%s]: %s | %s precios | Listas: %s | Usuarios: %s | Solicitudes: %s' % (
                partner.display_name, cid, reason, len(ids), ', '.join(lists.mapped('display_name')) or '-',
                ', '.join(map(str, detail['user_ids'])), ', '.join(s['key'] for s in item['jobs'])))
        run = self.env['sd.compute.price.queue.run'].sudo().create({
            'company_id': universe['company_id'], 'requested_by': actor_id,
            'planned_at': fields.Datetime.now(), 'job_ids': [fields.Command.set(jobs.ids)],
            'job_snapshot': snapshots,
            'snapshot_detail': '\n'.join('%s | versión %s | prioridad %s' % (s['key'], s['version'], s['priority']) for s in snapshots),
            'raw_total': plan['raw_total'], 'unique_total': plan['unique_total'], 'avoided_total': plan['avoided_total'],
            'blocked_total': sum(d['total'] for d in blocked_snapshot), 'blocked_snapshot': blocked_snapshot,
            'blocked_detail': '\n'.join(blocked_text), 'batch_count': len(batches),
            'max_pairs': max_pairs, 'max_products': max_products,
        })
        run.reference = 'PLAN/%08d' % run.id
        vals = []
        for batch in batches:
            products, users = jobs._prepare_nimax_batch_records(batch, universe)
            vals.append({
                'run_id': run.id, 'sequence': batch['sequence'], 'group_number': batch['group'],
                'product_count': len(products), 'partner_count': len(users), 'total': batch['total'],
                'product_ids_snapshot': list(batch['product_ids']), 'partner_ids_snapshot': list(batch['partner_ids']),
                'user_snapshot': [{'partner_id': u.as_partner_id.id, 'user_id': u.id, 'pricelist_id': u.as_pricelist.id} for u in users],
                'product_detail': '\n'.join('%s | %s' % (p.id, p.display_name) for p in products),
                'partner_detail': '\n'.join('%s | %s | Usuario %s | %s' % (u.as_partner_id.id, u.as_partner_id.display_name, u.id, u.as_pricelist.display_name) for u in users),
            })
        if vals:
            self.env['sd.compute.price.queue.run.line'].sudo().create(vals)
        return run


class SdComputePriceQueueEvent(models.Model):
    _name = 'sd.compute.price.queue.event'
    _description = 'NIMAX - Historial de solicitudes de recálculo'
    _rec_name = 'reason'
    _order = 'version desc, id desc'

    queue_id = fields.Many2one('sd.compute.price.queue', string='Solicitud consolidada',
                              required=True, index=True, ondelete='cascade', readonly=True)
    version = fields.Integer(string='Versión', required=True, readonly=True)
    requested_at = fields.Datetime(string='Fecha de solicitud', required=True, readonly=True)
    requested_by = fields.Many2one('res.users', string='Solicitado por', readonly=True)
    source_model = fields.Char(string='Modelo de origen', readonly=True)
    source_id = fields.Integer(string='ID de origen', readonly=True)
    source_name = fields.Char(string='Referencia de origen', readonly=True)
    reason = fields.Char(string='Motivo', required=True, readonly=True)
    changed_fields = fields.Text(string='Campos modificados', readonly=True)
    priority = fields.Integer(string='Prioridad', required=True, readonly=True)

    _queue_version_unique = models.Constraint(
        'UNIQUE(queue_id, version)', 'La versión de esta solicitud ya está registrada.')
