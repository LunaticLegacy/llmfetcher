"""Compactor request observations, separate from context state application."""
from dataclasses import asdict
import uuid
from ..llm_types import LLMRequestCancelled


class CompactionAttemptObserver:
    def __init__(self, store, compaction_id, *, logical=False, event_hook=None):
        self.store=store;self.compaction_id=compaction_id;self.logical=logical
        self.event_hook=event_hook;self.call_id=uuid.uuid4().hex;self.trace_attempt=None
        self.current=None;self.winning=None;self.backend=None

    def started(self, backend, request):
        self.current=self.store.begin_attempt(self.compaction_id,request,backend,logical=self.logical)
        self.backend=backend
        self.trace_attempt=uuid.uuid4().hex
        self._emit('agent:internal_request', {'request_snapshot':request.to_dict(),
                   'trace_backend':{'provider':backend.provider,'name':backend.name,'model':request.model}})

    def completed(self, text, usage):
        if self.current is None:raise ValueError('missing compaction request attempt')
        self.store.finish_attempt(self.current,raw_response=text,usage=asdict(usage) if usage is not None else None)
        self.winning=self.current
        value=asdict(usage) if usage is not None else None
        normalized={key:value.get(field,0) or 0 for key,field in [('input','input_tokens'),('output','output_tokens'),('total','total_tokens'),('cached','cached_tokens'),('reasoning','reasoning_tokens')]} if value else None
        self._emit('agent:internal_response', {'assistant_content':text,'usage':normalized})

    def failed(self, error, text=''):
        self._emit('agent:internal_failed', {'error':{'type':type(error).__name__,'message':str(error)},'cancelled':isinstance(error,LLMRequestCancelled)})
        if self.current is not None:
            self.store.finish_attempt(self.current,raw_response=text or None,
                error={'stage':'request','type':type(error).__name__,'message':str(error)[:1000]},
                status='cancelled' if isinstance(error,LLMRequestCancelled) or not isinstance(error,Exception) else 'failed')

    def _emit(self, event_type, data):
        if self.event_hook:
            self.event_hook(event_type, 'Internal compaction dispatch', {
                **data, 'trace_kind':'internal', 'purpose':'compaction',
                'compaction_id':self.compaction_id, 'trace_call_id':self.call_id,
                'trace_attempt_id':self.trace_attempt})
