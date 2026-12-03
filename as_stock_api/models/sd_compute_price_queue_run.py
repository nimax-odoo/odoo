# -*- coding: utf-8 -*-
import logging
from time import perf_counter
from psycopg2 import OperationalError, InterfaceError

from odoo import api, fields, models, _
from odoo.exceptions import ValidationError


_logger = logging.getLogger(__name__)


class _RollbackNimaxDiagnostic(Exception):
    """Force rollback of the price computation savepoint on success."""


def _validate_nimax_summary(summary, expected):
    keys = ('calculados', 'creados', 'actualizados', 'sin_cambios')
    if not isinstance(summary, dict) or any(
        type(summary.get(key)) is not int or summary[key] < 0 for key in keys
    ):
        raise ValidationError(_('NIMAX: resumen de cálculo inválido.'))
    if summary['calculados'] != expected or sum(summary[k] for k in keys[1:]) != expected:
        raise ValidationError(_('NIMAX: las cantidades calculadas no coinciden con el lote.'))
    return {key: summary[key] for key in keys}
def _nimax_scope_intersects(snapshot, product_ids, partner_ids):
    scope = snapshot['scope']
    if scope == 'product':
        return snapshot['product_id'] in product_ids
    if scope == 'partner':
        return snapshot['partner_id'] in partner_ids
    return snapshot['product_id'] in product_ids and snapshot['partner_id'] in partner_ids


class SdComputePriceQueueRun(models.Model):
    _name = 'sd.compute.price.queue.run'
    _description = 'NIMAX - Plan persistente de recálculo'
    _rec_name = 'reference'
    _order = 'id desc'

    reference = fields.Char(required=True, readonly=True, default='Plan NIMAX', string='Referencia')
    company_id = fields.Many2one('res.company', required=True, readonly=True, string='Compañía')
    state = fields.Selection([('planned', 'Planificado (sin ejecutar)'), ('processing', 'Procesando'),
                              ('done', 'Completado'), ('partial', 'Con incidencias'), ('error', 'Error')], required=True,
                             default='planned', readonly=True, string='Estado')
    requested_by = fields.Many2one('res.users', readonly=True, string='Preparado por')
    planned_at = fields.Datetime(required=True, readonly=True, string='Fecha de planificación')
    job_ids = fields.Many2many('sd.compute.price.queue', 'sd_price_run_queue_rel',
                               'run_id', 'queue_id', readonly=True, string='Solicitudes')
    job_snapshot = fields.Json(readonly=True, string='Versiones originales')
    snapshot_detail = fields.Text(readonly=True, string='Detalle de versiones')
    raw_total = fields.Integer(readonly=True, string='Cálculos elegibles sin consolidar')
    unique_total = fields.Integer(readonly=True, string='Cálculos elegibles únicos')
    avoided_total = fields.Integer(readonly=True, string='Cálculos elegibles evitados')
    blocked_total = fields.Integer(readonly=True, string='Combinaciones bloqueadas únicas')
    blocked_snapshot = fields.Json(readonly=True, string='Alcances bloqueados (datos)')
    blocked_detail = fields.Text(readonly=True, string='Motivos y alcance de bloqueos')
    batch_count = fields.Integer(readonly=True, string='Lotes planificados')
    max_pairs = fields.Integer(readonly=True, string='Máximo de precios por lote')
    max_products = fields.Integer(readonly=True, string='Máximo de productos por lote')
    line_ids = fields.One2many('sd.compute.price.queue.run.line', 'run_id', readonly=True, string='Lotes')


    started_at = fields.Datetime(readonly=True, string='Inicio')
    finished_at = fields.Datetime(readonly=True, string='Fin')
    last_error = fields.Text(readonly=True, string='Última incidencia')
    progress = fields.Float(compute='_compute_execution_totals', string='Avance (%)')
    calculated_total = fields.Integer(compute='_compute_execution_totals', string='Calculados')
    created_total = fields.Integer(compute='_compute_execution_totals', string='Creados')
    updated_total = fields.Integer(compute='_compute_execution_totals', string='Actualizados')
    unchanged_total = fields.Integer(compute='_compute_execution_totals', string='Sin cambios')
    failed_total = fields.Integer(compute='_compute_execution_totals', string='Precios con error')
    duration_total = fields.Float(compute='_compute_execution_totals', digits=(16, 2), string='Duración de cálculo (s)')

    @api.depends('unique_total', 'line_ids.state', 'line_ids.total',
                 'line_ids.real_calculated', 'line_ids.real_created',
                 'line_ids.real_updated', 'line_ids.real_unchanged', 'line_ids.real_seconds')
    def _compute_execution_totals(self):
        for run in self:
            done = run.line_ids.filtered(lambda l: l.state == 'done')
            failed = run.line_ids.filtered(lambda l: l.state == 'error')
            run.calculated_total = sum(done.mapped('real_calculated'))
            run.created_total = sum(done.mapped('real_created'))
            run.updated_total = sum(done.mapped('real_updated'))
            run.unchanged_total = sum(done.mapped('real_unchanged'))
            run.failed_total = sum(failed.mapped('total'))
            run.duration_total = sum(run.line_ids.mapped('real_seconds'))
            run.progress = 100.0 * run.calculated_total / run.unique_total if run.unique_total else 0.0

    diagnostic_passed_batches = fields.Integer(compute='_compute_diagnostic_totals', string='Lotes probados correctamente')
    diagnostic_failed_batches = fields.Integer(compute='_compute_diagnostic_totals', string='Lotes con error de prueba')
    diagnostic_calculated = fields.Integer(compute='_compute_diagnostic_totals', string='Precios probados')
    diagnostic_created = fields.Integer(compute='_compute_diagnostic_totals', string='Creaciones simuladas')
    diagnostic_updated = fields.Integer(compute='_compute_diagnostic_totals', string='Actualizaciones simuladas')
    diagnostic_unchanged = fields.Integer(compute='_compute_diagnostic_totals', string='Sin cambios (prueba)')
    diagnostic_seconds = fields.Float(compute='_compute_diagnostic_totals', digits=(16, 4), string='Segundos de prueba (último intento por lote)')
    diagnostic_progress = fields.Float(compute='_compute_diagnostic_totals', digits=(16, 2), string='Avance de pruebas (%)')

    @api.depends('unique_total', 'line_ids.diagnostic_state', 'line_ids.calculated_count',
                 'line_ids.created_count', 'line_ids.updated_count', 'line_ids.unchanged_count',
                 'line_ids.duration_seconds')
    def _compute_diagnostic_totals(self):
        for run in self:
            passed = run.line_ids.filtered(lambda line: line.diagnostic_state == 'passed')
            failed = run.line_ids.filtered(lambda line: line.diagnostic_state == 'failed')
            run.diagnostic_passed_batches = len(passed)
            run.diagnostic_failed_batches = len(failed)
            run.diagnostic_calculated = sum(passed.mapped('calculated_count'))
            run.diagnostic_created = sum(passed.mapped('created_count'))
            run.diagnostic_updated = sum(passed.mapped('updated_count'))
            run.diagnostic_unchanged = sum(passed.mapped('unchanged_count'))
            run.diagnostic_seconds = sum(run.line_ids.mapped('duration_seconds'))
            run.diagnostic_progress = 100.0 * run.diagnostic_calculated / run.unique_total if run.unique_total else 0.0

    @api.model
    def _nimax_worker_lock(self):
        """One worker per database. Lock lasts until the caller commits/rolls back."""
        if not self.env.su or not self.env.context.get('nimax_queue_execute'):
            raise ValidationError(_('NIMAX: ejecución interna no autorizada.'))
        if self.env.company.id != 1:
            raise ValidationError(_('NIMAX: procesador limitado a compañía 1.'))
        self.env.cr.execute('SELECT pg_try_advisory_xact_lock(%s, %s)', (193701, 19001))
        return self.env.cr.fetchone()[0]

    @api.model
    def _cron_process_nimax_queue(self):
        """
        Procesamiento automático de la cola NIMAX.
        Ejecuta un paso del procesador por transacción.
        """

        if not self.env.context.get('cron_id'):
            raise ValidationError(
                _('Este método debe ejecutarse desde el cron.')
            )

        Price = self.env['sd.compute.product.price'].sudo()

        Cron = self.env['ir.cron']

        # Verificar si está habilitada la automatización.
        if not Price._nimax_queue_enabled():
            Cron._commit_progress(remaining=0)
            return

        # Procesamiento exclusivo para NIMAX.
        company = self.env['res.company'].sudo().browse(1)

        Run = self.sudo().with_company(
            company
        ).with_context(
            allowed_company_ids=[company.id],
            nimax_queue_execute=True,
        )

        Queue = Run.env['sd.compute.price.queue'].sudo()

        Line = Run.env[
            'sd.compute.price.queue.run.line'
        ].sudo()

        # Ejecutar un paso del procesador.
        result = Run._nimax_process_step()

        status = result.get('status')

        # No continuar si existe otro cálculo activo
        # o no hay trabajo disponible.
        if status in ('idle', 'busy', 'changed'):

            Cron._commit_progress(remaining=0)

            return

        pending_jobs = Queue.search_count([
            ('state', '=', 'pending'),
        ])

        active_runs = Run.search_count([
            ('state', '=', 'processing'),
        ])

        pending_batches = Line.search_count([
            ('run_id.state', '=', 'processing'),
            ('state', '=', 'planned'),
        ])

        remaining = (
            pending_jobs
            + active_runs
            + pending_batches
        )

        _logger.info(
            "NIMAX CRON | Resultado: %s | "
            "Solicitudes pendientes: %s | "
            "Ejecuciones activas: %s | "
            "Lotes pendientes: %s",
            result,
            pending_jobs,
            active_runs,
            pending_batches,
        )

        Cron._commit_progress(
            processed=1,
            remaining=remaining,
        )
        
    @api.model
    def _nimax_process_step(self, job_ids=None):
        """One transaction-sized step: claim, execute one batch, or finalize.

        No explicit commit. Call from a fresh transaction for each step.
        job_ids restricts manual tests to explicit requests; never use in cron.
        """
        if not self._nimax_worker_lock():
            return {'status': 'busy'}
        Queue = self.env['sd.compute.price.queue'].sudo()
        run = self.search([('state', '=', 'processing')], order='id', limit=1)
        if run:
            if job_ids is not None and set(run.job_ids.ids) != set(job_ids):
                raise ValidationError(_('NIMAX: ya existe otra ejecución activa.'))
            if run.company_id != self.env.company:
                raise ValidationError(_('NIMAX: ejecución activa de otra compañía.'))
            line = run.line_ids.filtered(lambda l: l.state == 'planned')[:1]
            if line:
                line._nimax_execute_batch()
                return {'status': 'batch', 'run_id': run.id, 'line_id': line.id, 'state': line.state}
            run._nimax_finish_run()
            return {'status': 'finished', 'run_id': run.id, 'state': run.state}
        if Queue.search_count([('state', '=', 'processing')]):
            raise ValidationError(_('NIMAX: solicitudes procesando sin ejecución activa; revisar antes de continuar.'))
        if job_ids is not None:
            if not job_ids:
                raise ValidationError(_('NIMAX: indique solicitudes para la prueba.'))
            jobs = Queue.browse(sorted(set(job_ids))).exists()
            if set(jobs.ids) != set(job_ids):
                raise ValidationError(_('NIMAX: solicitud de prueba inexistente.'))
        else:
            jobs = Queue.search([('state', '=', 'pending')], limit=100)
        if not jobs:
            return {'status': 'idle'}
        # Acquire queue row locks in ID order, only for the claim transaction.
        Queue.flush_model()
        self.env.cr.execute('SELECT id FROM sd_compute_price_queue WHERE id IN %s ORDER BY id FOR UPDATE', (tuple(jobs.ids),))
        jobs.invalidate_recordset()
        if any(j.state != 'pending' or j.requested_version <= j.processed_version for j in jobs):
            return {'status': 'changed'}
        # Invalid/deleted scopes must not poison the entire queue.
        universe = Queue._get_nimax_pricing_universe()
        pids = set(universe['product_ids'])
        cids = set(universe['partner_ids']) | {i['partner_id'] for i in universe['issues']} | set(universe['partners_without_pricelist'])
        invalid = jobs.filtered(lambda j: (
            j.scope not in ('product', 'partner', 'pair') or
            (j.scope in ('product', 'pair') and j.product_id.id not in pids) or
            (j.scope in ('partner', 'pair') and j.partner_id.id not in cids)))
        if invalid:
            invalid.write({'state': 'error', 'last_error': _('Producto o cliente fuera del universo elegible.'), 'processing_version': 0})
            jobs -= invalid
        if not jobs:
            return {'status': 'invalid'}
        try:
            with self.env.cr.savepoint():
                run = jobs._create_nimax_run_preview(max_pairs=200, max_products=200)
        except ValidationError as exc:
            # Do not discard work; make the planning failure visible and retryable.
            jobs.write({'state': 'error', 'last_error': str(exc)[:4000], 'processing_version': 0})
            return {'status': 'planning_error', 'error': str(exc)}
        run.write({'state': 'processing', 'started_at': fields.Datetime.now(),
                   'reference': 'EJ/%08d' % run.id})
        for snap in run.job_snapshot:
            jobs.browse(snap['queue_id']).write({'state': 'processing', 'processing_version': snap['version'], 'last_error': False})
        return {'status': 'claimed', 'run_id': run.id, 'batches': run.batch_count}

    def _nimax_finish_run(self):
        self.ensure_one()
        if not self._nimax_worker_lock() or self.state != 'processing':
            raise ValidationError(_('NIMAX: finalización no autorizada.'))
        if any(l.state == 'planned' for l in self.line_ids):
            raise ValidationError(_('NIMAX: aún hay lotes pendientes.'))
        failed = self.line_ids.filtered(lambda l: l.state == 'error')
        blocked_jobs = {s['queue_id'] for b in self.blocked_snapshot or [] for s in b['jobs']}
        snapshots = self.job_snapshot or []
        jobs = self.job_ids.exists()
        if not snapshots or {s['queue_id'] for s in snapshots} != set(jobs.ids):
            raise ValidationError(_('NIMAX: solicitudes de ejecución inconsistentes.'))
        jobs.flush_recordset()
        self.env.cr.execute('SELECT id FROM sd_compute_price_queue WHERE id IN %s ORDER BY id FOR UPDATE', (tuple(jobs.ids),))
        jobs.invalidate_recordset()
        for snap in snapshots:
            job = jobs.browse(snap['queue_id'])
            version = snap['version']
            if job.state != 'processing' or job.processing_version != version or job.requested_version < version:
                raise ValidationError(_('NIMAX: cambió la reserva de la solicitud %s.') % job.scope_key)
            affected_failure = any(_nimax_scope_intersects(snap, l.product_ids_snapshot, l.partner_ids_snapshot) for l in failed)
            error = (_('Listas de precios en conflicto o ausentes.') if job.id in blocked_jobs else
                     _('Uno o más lotes terminaron con error.') if affected_failure else False)
            newer = job.requested_version > version
            vals = {'processing_version': 0, 'last_error': error,
                    'state': 'pending' if newer else ('error' if error else 'done')}
            if not error:
                vals['processed_version'] = version
            if newer and not error:
                vals['last_error'] = False
            job.write(vals)
        has_errors = bool(failed or self.blocked_total)
        has_success = any(l.state == 'done' for l in self.line_ids)
        self.write({'state': ('partial' if has_success else 'error') if has_errors else 'done',
                    'finished_at': fields.Datetime.now(),
                    'last_error': _('Revise los lotes con error y los bloqueos comerciales.') if has_errors else False})



class SdComputePriceQueueRunLine(models.Model):
    _name = 'sd.compute.price.queue.run.line'
    _description = 'NIMAX - Lote planificado de precios'
    _rec_name = 'sequence'
    _order = 'sequence, id'

    run_id = fields.Many2one('sd.compute.price.queue.run', required=True, index=True,
                             readonly=True, ondelete='cascade', string='Plan')
    sequence = fields.Integer(required=True, readonly=True, string='Lote')
    group_number = fields.Integer(required=True, readonly=True, string='Grupo')
    state = fields.Selection([('planned', 'Pendiente'), ('done', 'Completado'), ('error', 'Error')], required=True,
                             default='planned', readonly=True, string='Estado')
    product_count = fields.Integer(readonly=True, string='Productos')
    partner_count = fields.Integer(readonly=True, string='Clientes')
    total = fields.Integer(readonly=True, string='Precios previstos')
    product_ids_snapshot = fields.Json(readonly=True, string='IDs productos originales')
    partner_ids_snapshot = fields.Json(readonly=True, string='IDs clientes originales')
    user_snapshot = fields.Json(readonly=True, string='Usuarios y listas al planificar')
    product_detail = fields.Text(readonly=True, string='Productos (al planificar)')
    partner_detail = fields.Text(readonly=True, string='Clientes, usuarios y listas (al planificar)')
    _sequence_unique = models.Constraint('UNIQUE(run_id, sequence)', 'El número de lote debe ser único por plan.')
    _counts_valid = models.Constraint('CHECK(product_count > 0 AND partner_count > 0 AND total = product_count * partner_count)', 'Cantidad de combinaciones inválida.')

    real_calculated = fields.Integer(readonly=True, string='Calculados')
    real_created = fields.Integer(readonly=True, string='Creados')
    real_updated = fields.Integer(readonly=True, string='Actualizados')
    real_unchanged = fields.Integer(readonly=True, string='Sin cambios')
    real_attempts = fields.Integer(readonly=True, string='Intentos')
    real_seconds = fields.Float(readonly=True, digits=(16, 4), string='Duración acumulada (s)')
    real_error = fields.Text(readonly=True, string='Último error')

    def _nimax_execute_batch(self):
        self.ensure_one()
        run = self.run_id
        if not run._nimax_worker_lock() or run.state != 'processing' or self.state != 'planned':
            raise ValidationError(_('NIMAX: lote no reservado.'))
        if run.company_id != self.env.company:
            raise ValidationError(_('NIMAX: compañía incorrecta.'))
        snapshots = run.job_snapshot or []
        jobs = run.job_ids.exists()
        if not snapshots or {s['queue_id'] for s in snapshots} != set(jobs.ids):
            raise ValidationError(_('NIMAX: reserva inconsistente.'))
        for snap in snapshots:
            job = jobs.browse(snap['queue_id'])
            if (job.state != 'processing' or job.processing_version != snap['version']
                    or job.requested_version < snap['version'] or job.processed_version >= snap['version']
                    or job.scope != snap['scope'] or job.scope_key != snap['key']):
                raise ValidationError(_('NIMAX: reserva o alcance modificado.'))
        tick = perf_counter()
        attempts = self.real_attempts + 1
        try:
            with self.env.cr.savepoint():
                summary = self._nimax_compute_batch('Cola NIMAX')
        except (OperationalError, InterfaceError):
            # Connection/concurrency failures invalidate the outer transaction.
            raise
        except Exception as exc:
            _logger.exception('NIMAX error en lote %s, intento %s', self.id, attempts)
            self.write({'real_attempts': attempts, 'real_seconds': self.real_seconds + perf_counter() - tick,
                        'real_error': str(exc)[:4000], 'state': 'error' if attempts >= 3 else 'planned'})
        else:
            # Price changes and successful state are committed together by caller.
            self.write({'state': 'done', 'real_attempts': attempts,
                        'real_seconds': self.real_seconds + perf_counter() - tick, 'real_error': False,
                        'real_calculated': summary['calculados'], 'real_created': summary['creados'],
                        'real_updated': summary['actualizados'], 'real_unchanged': summary['sin_cambios']})

    diagnostic_state = fields.Selection([
        ('not_tested', 'Sin probar'), ('passed', 'Prueba correcta'), ('failed', 'Error de prueba'),
    ], default='not_tested', required=True, readonly=True, string='Estado de prueba')
    calculated_count = fields.Integer(readonly=True, string='Calculados (prueba)')
    created_count = fields.Integer(readonly=True, string='Creados (simulados)')
    updated_count = fields.Integer(readonly=True, string='Actualizados (simulados)')
    unchanged_count = fields.Integer(readonly=True, string='Sin cambios (prueba)')
    started_at = fields.Datetime(readonly=True, string='Inicio de prueba')
    finished_at = fields.Datetime(readonly=True, string='Fin de prueba')
    duration_seconds = fields.Float(readonly=True, digits=(16, 4), string='Duración de prueba (s)')
    attempt_count = fields.Integer(readonly=True, string='Intentos de prueba')
    error_message = fields.Text(readonly=True, string='Último error de prueba')

    def _nimax_calculate_preview_batch(self):
        """Internal transactional calculation; no commit. Only used by diagnostic here.

        Do not call directly as a production worker: no job reservation yet.
        """
        self.ensure_one()
        if not self.env.su:
            raise ValidationError(_('NIMAX: se requiere ejecución interna autorizada.'))
        if self.state != 'planned' or self.run_id.state != 'planned':
            raise ValidationError(_('NIMAX: se requiere un plan de diagnóstico.'))
        if self.env.company.id != self.run_id.company_id.id or self.env.company.id != 1:
            raise ValidationError(_('NIMAX: esta etapa está limitada a la compañía 1.'))
        # Do not trust stale previews. Match the version and scope of every job.
        snapshots = self.run_id.job_snapshot or []
        jobs = self.run_id.job_ids.exists()
        if not snapshots or len(snapshots) != len(jobs) or {s['queue_id'] for s in snapshots} != set(jobs.ids):
            raise ValidationError(_('NIMAX: las solicitudes del plan han cambiado.'))
        for snap in snapshots:
            job = jobs.browse(snap['queue_id'])
            if (job.state != 'pending' or job.requested_version != snap['version']
                    or job.processed_version >= snap['version']
                    or job.scope_key != snap['key'] or job.scope != snap['scope']
                    or (job.product_id.id or None) != snap['product_id']
                    or (job.partner_id.id or None) != snap['partner_id']):
                raise ValidationError(_('NIMAX: plan desactualizado; genere uno nuevo.'))
        return self._nimax_compute_batch('Prueba Cola NIMAX')

    def _nimax_compute_batch(self, source):

        self = self.with_context(
            nimax_strict_calculation=True
        )

        self.ensure_one()

        if not self.env.su or not 1 <= self.total <= 200:
            raise ValidationError(
                _('NIMAX: cálculo interno inválido.')
            )

        Queue = self.env['sd.compute.price.queue'].sudo()

        universe = Queue._get_nimax_pricing_universe()

        batch = {
            'product_ids': self.product_ids_snapshot,
            'partner_ids': self.partner_ids_snapshot,
            'total': self.total,
        }

        products, users = Queue._prepare_nimax_batch_records(
            batch,
            universe,
        )

        if (
            len(products) != self.product_count
            or len(users) != self.partner_count
            or len(products) * len(users) != self.total
        ):
            raise ValidationError(
                _('NIMAX: cambió la dimensión del lote.')
            )

        expected_users = {
            (
                s['partner_id'],
                s['user_id'],
                s['pricelist_id'],
            )
            for s in self.user_snapshot or []
        }

        current_users = {
            (
                u.as_partner_id.id,
                u.id,
                u.as_pricelist.id,
            )
            for u in users
        }

        if expected_users != current_users:
            raise ValidationError(
                _('NIMAX: cambiaron los usuarios o listas del plan.')
            )

        Price = self.env['sd.compute.product.price'].sudo()

        summary = Price.compute_price_fast(
            product_records=products,
            user_records=users,
            promo_ids=False,
            fuente=source,
        )

        self.env.flush_all()

        return _validate_nimax_summary(
            summary,
            self.total,
        )

    def _test_nimax_batch(self):
        """Run a single diagnostic with a rollback of price writes on success/failure.

        Only diagnostic metrics are written after rollback. Caller controls the
        outer transaction; no commits, claims, cron, or queue version changes.
        """
        self.ensure_one()
        if not self.env.su or not self.env.context.get('nimax_queue_diagnostic'):
            raise ValidationError(_('NIMAX: prueba interna no autorizada.'))
        if self.state != 'planned' or self.run_id.state != 'planned':
            raise ValidationError(_('NIMAX: no es un plan de diagnóstico.'))
        start = fields.Datetime.now()
        tick = perf_counter()
        attempt = self.attempt_count + 1
        result = None
        error = False
        try:
            with self.env.cr.savepoint():
                result = self._nimax_calculate_preview_batch()
                # Revert all price writes even when the calculation succeeds.
                raise _RollbackNimaxDiagnostic()
        except _RollbackNimaxDiagnostic:
            pass
        except ValidationError as exc:
            result = None
            error = str(exc)
            _logger.warning('NIMAX diagnostic batch %s: %s', self.id, error)
        # Unexpected exceptions (including PostgreSQL serialization failures)
        # propagate to the caller instead of being mistaken for valid results.
        duration = perf_counter() - tick
        vals = {
            'diagnostic_state': 'passed' if result is not None else 'failed',
            'started_at': start, 'finished_at': fields.Datetime.now(),
            'duration_seconds': duration, 'attempt_count': attempt,
            'error_message': error,
            'calculated_count': result['calculados'] if result else 0,
            'created_count': result['creados'] if result else 0,
            'updated_count': result['actualizados'] if result else 0,
            'unchanged_count': result['sin_cambios'] if result else 0,
        }
        self.write(vals)
        return vals
