"""Compactor request observations, separate from context state application."""
from dataclasses import asdict
from ..llm_types import LLMRequestCancelled


class CompactionAttemptObserver:
    def __init__(self, store, compaction_id, *, logical=False):
        self.store=store;self.compaction_id=compaction_id;self.logical=logical
        self.current=None;self.winning=None;self.backend=None

    def started(self, backend, request):
        self.current=self.store.begin_attempt(self.compaction_id,request,backend,logical=self.logical)
        self.backend=backend

    def completed(self, text, usage):
        if self.current is None:raise ValueError('missing compaction request attempt')
        self.store.finish_attempt(self.current,raw_response=text,usage=asdict(usage) if usage is not None else None)
        self.winning=self.current

    def failed(self, error, text=''):
        if self.current is not None:
            self.store.finish_attempt(self.current,raw_response=text or None,
                error={'stage':'request','type':type(error).__name__,'message':str(error)[:1000]},
                status='cancelled' if isinstance(error,LLMRequestCancelled) or not isinstance(error,Exception) else 'failed')
