"""Single-node Task API adapter. Consumers inject the desktop and own the listener.

A ledger belongs to exactly one service process. Peer dispatch requires a separate
ownership grant and is deliberately unavailable through this local adapter.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import fcntl
import hashlib
import json
import os
import secrets
import threading

import acp_context
import api_scheduler
import model_identity
from api_web import AX, WEB, WebFailure
from api_grants import ConflictingTurn, NoQuorum
from api_membership import turn_prefix
from api_store import TERMINAL_STATUSES


class ServiceError(Exception):
    def __init__(self, http_status, code, message):
        self.http_status, self.code = http_status, code
        super().__init__(message)


class NativeDesktop:
    """Call the existing task implementation without changing the ACP or M6 routes."""
    def __init__(self, server_module=None):
        if server_module is None:
            import server
            server_module = server
        self.server = server_module

    @staticmethod
    def task_id(turn_id):
        return 'acp-api-' + hashlib.sha256(str(turn_id).encode()).hexdigest()[:32]

    @classmethod
    def _task_ids(cls, turn_id):
        native = cls.task_id(turn_id)
        return (native, turn_id) if native != turn_id else (native,)

    @classmethod
    def _with_legacy_task_id(cls, operation, turn_id, *args, **kwargs):
        native, *legacy = cls._task_ids(turn_id)
        result = operation(native, *args, **kwargs)
        if isinstance(result, dict) and result.get('status') == 'unknown_task':
            for task_id in legacy:
                result = operation(task_id, *args, **kwargs)
                if not (isinstance(result, dict) and result.get('status') == 'unknown_task'):
                    break
        return result

    def catalog(self):
        return self.server.read_model_catalog('task')

    def quota(self):
        return self.server.call('gemini_get_weekly_quota', {'mode':'task'})

    def submit(self, args):
        # The first native task gets a capture session. Continuations already
        # identify their native parent and must not be treated as first turns.
        acp_session = None if args.get('continue_from_task_id') else args.get('task_id')
        return self.server.call('gemini_submit_task', args, acp_session=acp_session)

    def query(self, tid):
        return self._with_legacy_task_id(
            lambda task_id: self.server.call('gemini_get_result', {'task_id': task_id}), tid,
        )

    def stop(self, tid):
        return self._with_legacy_task_id(self.server.stop_task, tid)

    def answer(self, tid, question, answers):
        return self._with_legacy_task_id(
            lambda task_id: self.server.answer_task_input(
                task_id, question['text'], question['options'], answers, cancelled=None,
            ), tid,
        )

    def artifacts(self, tid, result):
        # Use only native media that server.expose tied to this task's marker.
        task_ids = self._task_ids(tid)
        if result.get('task_id') and result['task_id'] not in task_ids:
            return
        for entry in result.get('media') or []:
            for task_id in task_ids:
                root = self.server.SUPPORT/'outputs'/task_id
                path = root/entry['name']
                if (path.parent != root or root.is_symlink() or path.is_symlink() or
                        str(path)!=entry.get('path') or entry.get('bytes',0)>10*1024*1024):
                    continue
                with path.open('rb') as stream:
                    data = stream.read(10*1024*1024+1)
                if hashlib.sha256(data).hexdigest()==entry.get('digest') and len(data)==entry.get('bytes'):
                    yield path.name,entry['mime_type'],data
                    break

    def ready(self):
        if self.server.call('gemini_health', {}).get('status') != 'ready':
            return False
        ping = getattr(self.server, 'daemon_ping', None)
        invoke_daemon = getattr(self.server, 'invoke_daemon', None)
        if not callable(ping) or not callable(invoke_daemon):
            return True
        try:
            probe = ping(timeout=0.8)
        except Exception:
            return False
        if not isinstance(probe, dict) or probe.get('submission_probe') is not True:
            return True
        try:
            admission = invoke_daemon('submit-readiness', 1.5)
        except Exception:
            return False
        if not isinstance(admission, dict) or admission.get('status') != 'ready':
            return False
        return not (probe.get('pid') and admission.get('pid') and probe['pid'] != admission['pid'])


def catalog(rows):
    aliases = {value[0]: api_scheduler.normalize_model_name(value[0]) for value in model_identity.TIERS.values()}
    return {aliases.get(slug, slug): item for slug, item in model_identity.index_task_models(rows).items()}


def native_request(turn, normalized, selected, root, *, desktop_task_id=None):
    parts = normalized['parts']
    if any(block['type'] not in ('text','image','resource') for block in parts):
        raise ValueError('Only embedded resources and text are supported')
    message = '\n'.join(p['text'] for p in parts if p['type'] == 'text')
    task_id = desktop_task_id or turn['turn_id']
    args = {'task_id': task_id, 'message': message or '请查看随附图片。', 'model': selected['label']}
    effort = normalized.get('effort')
    if effort and effort != 'auto':
        args['effort'] = effort
    if turn.get('continue_from_task_id'):
        args['continue_from_task_id'] = (desktop_task_id and NativeDesktop.task_id(turn['continue_from_task_id'])) or turn['continue_from_task_id']
    files, _ = acp_context.prompt_attachments(parts, root/turn['turn_id'])
    if files:
        args['files'] = files
    return args


def request_fingerprint(normalized):
    raw = json.dumps(normalized, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    return hashlib.sha256(raw.encode()).hexdigest()


class TaskService:
    def __init__(self, store, desktop, node, *, poll=1.0, queue_limit=32, quorum=None, files=None,
                 max_capacity=None, capacity=None, web=None):
        self.web = web
        self._web_cancel = {}
        self.files = files
        self.draining = False
        if isinstance(desktop, NativeDesktop) and quorum is None:
            raise ValueError('A native executor requires a quorum provider')
        self.quorum = quorum
        self.store, self.desktop, self.node = store, desktop, node
        self.poll, self.queue_limit = poll, queue_limit
        self._stopping = threading.Event()
        self._staging = set()
        self._guard = threading.RLock()
        self._owner = os.open(str(store.path)+'.owner', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(self._owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(self._owner)
            raise
        self.max_capacity = max_capacity or api_scheduler.DEFAULT_NODE_HARD_CAPS.get(node,3)
        self.capacity = capacity or self.max_capacity
        self._executor = ThreadPoolExecutor(max_workers=self.max_capacity)
        try:
            self.reconcile_releases()
            for turn in store.open_turns():
                if turn['node'] != node:
                    raise RuntimeError('Ledger contains work for a different node')
                if turn['status'] == 'queued':
                    self._resume_queue(turn)
                elif turn.get('driver') == WEB:
                    self._change(turn,'failed',code='web_delivery_unknown',http_status=502)
                elif turn['status'] != 'needs_input':
                    self._executor.submit(self._observe, turn)
        except Exception:
            self.close()
            raise

    def close(self):
        with self._guard:
            if self._stopping.is_set():
                return
            self._stopping.set()
            for tid, cancelled in self._web_cancel.items():
                cancelled.set()
                self.web.cancel(tid)
        self._executor.shutdown(wait=True)
        os.close(self._owner)

    def ready(self):
        return {'ready': not self.draining and not self._stopping.is_set() and self.desktop.ready(), 'node': self.node}

    def models(self, client):
        rows = catalog(self.desktop.catalog())
        result = [{'id':name, 'object':'model','owned_by':'gemini-desktop',
                   'efforts':[v['value'] for v in row.get('efforts', [])]} for name,row in rows.items()]
        if result:
            result.append({'id':'gemini-auto', 'object':'model', 'owned_by':'gemini-desktop'})
        return result

    def get(self, client, turn_id):
        return self.store.get(client, turn_id)

    def events(self, client, turn_id, after=0):
        return self.store.events(client, turn_id, after)

    def _change(self, turn, status, **fields):
        release = self.quorum is not None and status in TERMINAL_STATUSES and (
            turn['status'] != 'queued' or turn['turn_id'].startswith(turn_prefix(self.node)))
        changed = self.store.update(turn['client'], turn['turn_id'], {turn['status']}, status,
                                    release_pending=release, **fields)
        if release:
            self.reconcile_releases()
        if self.files and status in TERMINAL_STATUSES:
            self.files.release(turn['client'],turn['turn_id'])
        if changed.get('next_turn_id') and not self._stopping.is_set():
            self._resume_queue(self.get(changed['client'],changed['next_turn_id']))
        return changed

    def _resume_queue(self,turn):
        payload = self.store.queued_input(turn['turn_id'])
        if payload is None:
            self._change(turn,'failed',code='interrupted_before_submit')
            return
        selected = self._select_web(payload) or catalog(self.desktop.catalog()).get(turn['model'])
        if payload.get('web_chat') and self.web and not self.web.fallback and not (selected or {}).get('web'):
            selected = None
        if selected is None:
            self._change(turn,'failed',code='model_unavailable')
            return
        self._executor.submit(self._execute, turn, payload, selected)

    def reconcile_releases(self):
        if self.quorum is None:
            return
        for item in self.store.releases():
            try:
                self.quorum.finish(self.store.grant(item),item['status'])
            except NoQuorum:
                continue
            self.store.released(item['turn_id'])

    def _select_web(self, request):
        if self.web and request.get('web_chat'):
            row = self.web.select(request)
            if row:
                return {'label':row['id'],'wire_model':row.get('wire_id', row['id']),
                        'web':True,'efforts':[{'value':v} for v in row['efforts']]}
        return None

    def submit(self, client, key, normalized, *, reservation=None, notify=None):
        fingerprint = request_fingerprint(normalized)
        if reservation and (self.quorum is None or reservation.owner!=self.node or
                            reservation.client!=client or reservation.key!='key:'+key or
                            reservation.fingerprint!=fingerprint or reservation.session!=normalized.get('session_id')):
            raise ServiceError(409,'invalid_reservation','The execution grant does not match the request.')
        sid = normalized.get('session_id')
        with self._guard:
            if self._stopping.is_set():
                raise ServiceError(503, 'draining', 'This node is draining.')
            if key is not None:
                try:
                    existing = self.store.lookup(client, key, fingerprint)
                except ValueError as exc:
                    raise ServiceError(409,'idempotency_conflict','This retry key refers to a different request.') from exc
                if existing is not None:
                    return existing
            if self.draining:
                raise ServiceError(503, 'draining', 'This node is draining.')
            if normalized.get('environment') not in (None, 'auto', self.node):
                raise ServiceError(503, 'node_unavailable', 'The pinned node is unavailable here.')
            if len(self.store.open_turns()) >= self.queue_limit:
                raise ServiceError(429,'queue_full','Task queue is full.')
            web = self._select_web(normalized)
            if self.web and normalized.get('web_chat') and not web and not self.web.fallback:
                raise ServiceError(503,'web_unavailable','Web Task driver unavailable.')
            if web:
                model, selected = web['label'],web
            else:
                rows = self.desktop.catalog()
                available = catalog(rows)
                asked = normalized.get('model') or 'gemini-auto'
                asked = model_identity.resolve_slug(asked, model_identity.index_task_models(rows))
                previous = self.store.latest(client, sid) if sid else None
                text = '\n'.join(p['text'] for p in normalized['parts'] if p['type']=='text')
                images = sum(p['type']=='image' for p in normalized['parts'])
                if sum(p['type']!='text' for p in normalized['parts']) > 10:
                    raise ValueError('At most ten attachments are supported')
                model, _ = api_scheduler.select_auto_model(asked, list(available),
                    session_model=previous and previous['model'], prompt_hint=text,
                    context_chars=len(text), attachment_count=images)
                if model not in available:
                    raise ValueError('Requested Task model is unavailable')
                selected = available[model]
            if normalized.get('effort') not in (None, 'auto', *(v['value'] for v in selected.get('efforts', []))):
                raise ValueError('This model does not support the requested reasoning effort')
            try:
                turn, created = self.store.create(client, key, fingerprint, sid, model, self.node,
                                                  proposed_id=reservation.turn_id if reservation else None,
                                                  queued_input=normalized)
            except ValueError as exc:
                raise ServiceError(409,'turn_conflict','A turn is active or the retry key is already in use.') from exc
            if created:
                self._executor.submit(self._execute, turn, normalized, selected, notify)
            return turn

    def _execute(self, turn, request, selected, notify=None):
        # Lowering capacity never cancels a native turn. Reserve before staging
        # so concurrent entry points cannot overbook a newly reduced limit.
        while not self._stopping.is_set():
            with self._guard:
                if self.get(turn['client'],turn['turn_id'])['status'] != 'queued':
                    return
                opened = self.store.open_turns()
                used = sum(t['status'] in ('running','verifying_delivery') for t in opened)
                if used + len(self._staging)<self.capacity:
                    self._staging.add(turn['turn_id'])
                    break
            self._stopping.wait(0.2)
        else:
            return
        try:
            self._dispatch(turn,request,selected,notify)
        finally:
            with self._guard:
                self._staging.discard(turn['turn_id'])

    def _dispatch(self, turn, request, selected, notify=None):
        try:
            if self.files and any(p['type']=='file' for p in request['parts']):
                request = dict(request, parts=self.files.expand(turn['client'], request['parts'], turn['turn_id']))
            native = isinstance(self.desktop, NativeDesktop)
            args = native_request(turn, request, selected, self.store.path.parent/'attachments',
                                  desktop_task_id=self.desktop.task_id(turn['turn_id']) if native else None)
            if native and turn.get('continue_from_task_id') and hasattr(self.desktop.server, 'read_journal'):
                with self.desktop.server.read_journal() as db:
                    if self.desktop.server.read_task(db, args['continue_from_task_id']) is None:
                        legacy = self.desktop.server.read_task(db, turn['continue_from_task_id'])
                        if legacy and legacy.get('status') == 'completed':
                            args['continue_from_task_id'] = turn['continue_from_task_id']
        except (OSError, ValueError, TypeError, KeyError, ServiceError):
            with self._guard:
                if self.get(turn['client'],turn['turn_id'])['status'] == 'queued':
                    self._change(turn,'failed',code='attachment_invalid')
            return
        with self._guard:
            if self._stopping.is_set() or self.get(turn['client'],turn['turn_id'])['status'] != 'queued':
                return
            if self.quorum is not None:
                claim = self.store.grant(turn)
                try:
                    granted = self.quorum.acquire(claim)
                except NoQuorum:
                    self._change(turn, 'failed', code='no_quorum', http_status=503)
                    return
                except ConflictingTurn:
                    self._change(turn, 'failed', code='turn_conflict', http_status=409)
                    return
                if granted != claim:
                    self._change(turn, 'failed', code='owned_elsewhere', http_status=409,
                                 original_turn_id=granted.turn_id, execution_node=granted.owner)
                    return
                if not self.quorum.start(claim):
                    self._change(turn, 'failed', code='dispatch_unconfirmed', http_status=503)
                    return
            tid = turn['turn_id']
            web = selected.get('web',False)
            turn = self._change(turn,'running',driver=WEB if web else AX)
            self._staging.discard(tid)
            if web:
                cancelled = self._web_cancel[tid] = threading.Event()
        if web:
            try:
                wire_model = selected.get("wire_model")
                if wire_model and wire_model != selected.get("label"):
                    result = self.web.complete(tid, selected['label'], args['message'], args.get('effort'), notify,
                                               cancelled.is_set, wire_model)
                else:
                    result = self.web.complete(tid, selected['label'], args['message'], args.get('effort'), notify,
                                               cancelled.is_set)
            except WebFailure as exc:
                failure = exc
            except Exception:
                failure = WebFailure('web_delivery_unknown')
            else:
                failure = None
            with self._guard:
                self._web_cancel.pop(tid,None)
                if cancelled.is_set():
                    self._change(turn,'cancelled')
                    return
                if not failure:
                    self._change(turn,'completed',text=result['content'],reasoning_content=result['reasoning_content'])
                    return
                if not failure.retry or not self.web.fallback:
                    self._change(turn,'failed',code=failure.code,http_status=502)
                    return
                model = api_scheduler.normalize_model_name(selected['label'].removesuffix('-task'))
                try:
                    fallback = catalog(self.desktop.catalog()).get(model) if self.desktop.ready() else None
                except (OSError,RuntimeError,ValueError):
                    fallback = None
                if (not fallback or
                        args.get('effort') not in (None,*(v['value'] for v in fallback.get('efforts',[])))):
                    self._change(turn,'failed',code='fallback_unavailable',http_status=503)
                    return
                args['model'] = fallback['label']
                turn = self._change(turn,'running',model=model,driver=AX,fallback_reason=failure.code)
        try:
            result = self.desktop.submit(args)
            if result.get('status')=='busy':
                result = {'status':'not_submitted','code':'desktop_busy'}
        except Exception:
            result = {'status':'submission_unknown'}
        self._observe(turn, result)

    def _observe(self, turn, result=None):
        # Once dispatch starts every retry queries the same ID. Never re-submit.
        tid = turn['turn_id']
        while not self._stopping.is_set():
            if result is None:
                try:
                    result = self.desktop.query(tid)
                except Exception:
                    result = {'status':'submission_unknown'}
            with self._guard:
                current = self.get(turn['client'], tid)
                if current['status'] in TERMINAL_STATUSES or current['status']=='needs_input':
                    return
                turn = self._record(current, result)
            if turn['status'] in TERMINAL_STATUSES or turn['status']=='needs_input':
                return
            result = None
            if self._stopping.wait(self.poll):
                return

    def _record(self, turn, result):
        status = result.get('status')
        if status == 'completed':
            text = result.get('reply_markdown') or result.get('reply')
            artifacts = []
            if self.files and result.get('media') and hasattr(self.desktop,'artifacts'):
                try:
                    for name,mime,data in self.desktop.artifacts(turn['turn_id'],result):
                        artifacts.append(self.files.publish(turn['client'],turn['turn_id'],name,mime,data))
                except (OSError,KeyError,TypeError,ValueError):
                    return self._change(turn,'failed',code='artifact_unavailable',question=None)
            if isinstance(text,str) and text.strip() or artifacts:
                return self._change(turn,'completed',text=text or '',question=None,artifacts=artifacts)
        if result.get('code') in ('gemini_turn_stopped','stopped_before_binding','submission_cancelled'):
            return self._change(turn,'cancelled',question=None)
        if status == 'busy':
            return turn
        if status in ('not_submitted','task_failed'):
            return self._change(turn,'failed',code=result.get('code') or status,question=None)
        if status == 'attention_required' and result.get('phase') == 'user_input_required':
            question = {'id':secrets.token_hex(12),'text':result.get('input_question',''),
                        'options':result.get('input_options',[]), 'multiple':bool(result.get('input_multi_select')),
                        'custom':bool(result.get('input_allows_custom_text') or result.get('input_text_mode')),
                        'skip':bool(result.get('input_can_skip'))}
            return self._change(turn,'needs_input',question=question)
        target = 'running' if status == 'running' else 'verifying_delivery'
        if turn['status']==target:
            return turn
        return self._change(turn,target,question=None)

    def control(self, client, turn_id, action, body):
        with self._guard:
            turn = self.get(client,turn_id)
            if self.quorum is not None and turn['status'] not in TERMINAL_STATUSES | {'queued'}:
                if not self.quorum.confirm(self.store.grant(turn)):
                    raise ServiceError(503,'no_quorum','Cannot confirm execution ownership.')
            if turn_id in self._web_cancel:
                if action!='cancel':
                    raise ServiceError(409,'unsupported_control','Only cancellation is available for Web turns.')
                self._web_cancel[turn_id].set()
                self.web.cancel(turn_id)
                return turn
            if action=='cancel':
                if turn['status'] in TERMINAL_STATUSES:
                    return turn
                if turn['status']=='queued':
                    return self._change(turn,'cancelled')
                result = self.desktop.stop(turn_id)
                updated = self._record(turn,result)
                if turn['status']=='needs_input' and updated['status'] in ('running','verifying_delivery'):
                    self._executor.submit(self._observe,updated)
                return updated
            if action=='steer':
                text = body.get('text')
                mid = body.get('message_id') or secrets.token_hex(12)
                if not isinstance(text,str) or not text.strip() or len(text)>32768 or not isinstance(mid,str) or len(mid)>128:
                    raise ValueError('An instruction of 1–32768 characters is required')
                try:
                    self.store.steer(client,turn_id,text.strip(),mid)
                except ValueError as exc:
                    raise ServiceError(409,'steer_conflict',str(exc)) from exc
                return dict(turn,steering='queued_for_next_turn',message_id=mid)
            if action!='input':
                raise ValueError('Unknown task operation')
            card = turn.get('question')
            if turn['status']!='needs_input' or not card or card['id']!=body.get('question_id'):
                raise ServiceError(409,'question_changed','Refresh the pending question.')
            answers = body.get('answers')
            if not isinstance(answers,list) or not answers or not all(isinstance(a,str) and a.strip() for a in answers):
                raise ValueError('A nonempty answer list is required')
            if len(set(answers)) != len(answers) or (len(answers)>1 and not card['multiple']):
                raise ValueError('Invalid number of selections')
            if not ((answers==['__skip__'] and card['skip']) or (card['custom'] and len(answers)==1)
                    or all(a in card['options'] for a in answers)):
                raise ValueError('Invalid selection')
            claimed = self._change(turn,'verifying_delivery',question=None)
            try:
                response = self.desktop.answer(turn_id,card,answers)
                if response.get('status') not in {'input_submitted','input_selected','input_skipped'}:
                    raise ServiceError(409,'answer_unconfirmed','Review the native question before retrying.')
                claimed = self._change(claimed,'running')
                return claimed
            finally:
                self._executor.submit(self._observe,claimed)
