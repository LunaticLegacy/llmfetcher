"""Transactional context heads, immutable summaries and compaction history."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, asdict, is_dataclass
import json
from pathlib import Path
import sqlite3
import time
from typing import Any, Iterator
from uuid import uuid4

from .base import checkpoint_lock


# Cross-process write budget, in milliseconds. Routine transcript writes give
# up quickly; provisioning and reconciliation run while a whole compaction
# sweep may still hold the SQLite write lock, so they keep the long budget.
CONTEXT_WRITE_BUSY_TIMEOUT_MS = 5000
CONTEXT_ARCHIVE_BUSY_TIMEOUT_MS = 30000


CONTEXT_SCHEMA = """
BEGIN IMMEDIATE;
-- Durable context schema. Fresh databases only; never run as a legacy migration.
-- Database format version, independent of the context.json pointer format.
PRAGMA foreign_keys = ON;
PRAGMA user_version = 1;

-- Existing row shapes retained. A successful compaction moves, not copies,
-- its selected active rows from messages to archive in the commit transaction.
CREATE TABLE messages (
    timeline INTEGER PRIMARY KEY,
    payload TEXT NOT NULL CHECK (json_valid(payload))
);
CREATE TABLE archive (
    timeline INTEGER PRIMARY KEY,
    payload TEXT NOT NULL CHECK (json_valid(payload))
);
CREATE TABLE tool_results (
    result_id TEXT PRIMARY KEY NOT NULL,
    payload TEXT NOT NULL CHECK (json_valid(payload))
);

-- summary_id is exactly ContextSummaryItem.item_id, not a second identity.
-- Generated summaries may exist without being the active summary.
CREATE TABLE summaries (
    summary_id TEXT PRIMARY KEY NOT NULL,
    timeline INTEGER NOT NULL CHECK (timeline >= 0),
    abstract TEXT NOT NULL CHECK (length(trim(abstract)) > 0),
    source_item_ids_json TEXT NOT NULL CHECK (json_valid(source_item_ids_json) AND json_type(source_item_ids_json) = 'array'),
    source_timelines_json TEXT NOT NULL CHECK (json_valid(source_timelines_json) AND json_type(source_timelines_json) = 'array'),
    source_result_ids_json TEXT NOT NULL CHECK (json_valid(source_result_ids_json) AND json_type(source_result_ids_json) = 'array'),
    origin TEXT NOT NULL CHECK (origin IN ('compaction', 'context_edit')),
    created_at REAL NOT NULL
);

CREATE TABLE compactions (
    compaction_id TEXT PRIMARY KEY NOT NULL,
    execution_id TEXT,
    handler_id TEXT NOT NULL CHECK (handler_id IN ('linear', 'graph')),
    trigger_kind TEXT NOT NULL CHECK (trigger_kind IN ('threshold', 'manual', 'image_budget')),
    round INTEGER NOT NULL CHECK (round >= 0),
    status TEXT NOT NULL CHECK (status IN ('started', 'generated', 'committed', 'failed', 'cancelled', 'interrupted', 'superseded')),
    base_revision INTEGER NOT NULL CHECK (base_revision >= 0),
    base_checkpoint_generation TEXT NOT NULL,
    base_summary_id TEXT REFERENCES summaries(summary_id),
    -- Exact logical plan: text, system_prompt, temperature, max_tokens,
    -- messages, omitted, threshold, round. Never reconstruct this after the call.
    plan_json TEXT NOT NULL CHECK (json_valid(plan_json) AND json_type(plan_json) = 'object'),
    -- Explicit archive/retain item IDs + timelines. This is NOT the same as
    -- input inclusion: the compactor may omit or partially truncate input.
    boundary_json TEXT NOT NULL CHECK (json_valid(boundary_json) AND json_type(boundary_json) = 'object'),
    output_summary_id TEXT UNIQUE REFERENCES summaries(summary_id),
    output_attempt_id TEXT REFERENCES compaction_attempts(attempt_id),
    committed_checkpoint_generation TEXT UNIQUE,
    started_at REAL NOT NULL,
    generated_at REAL,
    committed_at REAL,
    finished_at REAL,
    error_json TEXT CHECK (error_json IS NULL OR (json_valid(error_json) AND json_type(error_json) = 'object')),
    CHECK (status NOT IN ('generated', 'committed') OR (output_summary_id IS NOT NULL AND output_attempt_id IS NOT NULL AND generated_at IS NOT NULL)),
    CHECK (status != 'committed' OR (committed_checkpoint_generation IS NOT NULL AND committed_at IS NOT NULL)),
    CHECK (status = 'committed' OR (committed_checkpoint_generation IS NULL AND committed_at IS NULL)),
    CHECK (status IN ('started', 'generated') OR finished_at IS NOT NULL)
);
CREATE INDEX compactions_by_time ON compactions(started_at DESC, compaction_id);
CREATE INDEX compactions_by_execution ON compactions(execution_id, started_at DESC);
-- One mutable compactor per Agent database; normal context commits may still
-- advance revision and cause a generated compaction to become superseded.
CREATE UNIQUE INDEX one_open_compaction ON compactions((1))
    WHERE status IN ('started', 'generated');

-- One row for each observable LLMFetcher dispatch, including its retry/fallback.
-- Hidden SDK retries require transport instrumentation and are not implied here.
CREATE TABLE compaction_attempts (
    attempt_id TEXT PRIMARY KEY NOT NULL,
    compaction_id TEXT NOT NULL REFERENCES compactions(compaction_id),
    ordinal INTEGER NOT NULL CHECK (ordinal >= 1),
    status TEXT NOT NULL CHECK (status IN ('started', 'succeeded', 'failed', 'cancelled', 'interrupted')),
    provider TEXT NOT NULL,
    backend_name TEXT NOT NULL,
    model TEXT NOT NULL,
    -- Provider-neutral RemoteRequestSnapshot captured at dispatch; images
    -- must be encoded as durable references. No API key or endpoint fields.
    request_json TEXT NOT NULL CHECK (json_valid(request_json) AND json_type(request_json) = 'object'),
    raw_response TEXT,
    -- Existing TokenUsage serialization, without introducing a new usage IR.
    usage_json TEXT CHECK (usage_json IS NULL OR (json_valid(usage_json) AND json_type(usage_json) = 'object')),
    started_at REAL NOT NULL,
    finished_at REAL,
    duration_ms REAL CHECK (duration_ms IS NULL OR duration_ms >= 0),
    error_json TEXT CHECK (error_json IS NULL OR (json_valid(error_json) AND json_type(error_json) = 'object')),
    UNIQUE(compaction_id, ordinal),
    CHECK (status = 'started' OR finished_at IS NOT NULL)
);

-- Singleton canonical head; metadata changes with transcript/summary commits.
-- revision/generation identify commits, NOT historical transcript snapshots.
CREATE TABLE context_state (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    context_id TEXT NOT NULL UNIQUE,
    revision INTEGER NOT NULL CHECK (revision >= 0),
    checkpoint_generation TEXT NOT NULL,
    handler_id TEXT NOT NULL CHECK (handler_id IN ('linear', 'graph')),
    round INTEGER NOT NULL CHECK (round >= 0),
    compress_threshold INTEGER NOT NULL CHECK (compress_threshold > 0),
    current_summary_id TEXT REFERENCES summaries(summary_id),
    last_compaction_id TEXT REFERENCES compactions(compaction_id),
    handler_state_json TEXT NOT NULL CHECK (json_valid(handler_state_json) AND json_type(handler_state_json) = 'object'),
    updated_at REAL NOT NULL
);

CREATE TRIGGER compaction_status_transition BEFORE UPDATE OF status ON compactions
WHEN NEW.status != OLD.status AND NOT (
    (OLD.status = 'started' AND NEW.status IN ('generated', 'failed', 'cancelled', 'interrupted')) OR
    (OLD.status = 'generated' AND NEW.status IN ('committed', 'failed', 'cancelled', 'interrupted', 'superseded'))
)
BEGIN
    SELECT RAISE(ABORT, 'invalid compaction status transition');
END;

CREATE TRIGGER attempt_status_transition BEFORE UPDATE OF status ON compaction_attempts
WHEN NEW.status != OLD.status AND NOT (
    OLD.status = 'started' AND NEW.status IN ('succeeded', 'failed', 'cancelled', 'interrupted')
)
BEGIN
    SELECT RAISE(ABORT, 'invalid compaction attempt status transition');
END;

CREATE TRIGGER current_compaction_must_be_committed BEFORE UPDATE OF last_compaction_id ON context_state
WHEN NEW.last_compaction_id IS NOT NULL AND NOT EXISTS (
    SELECT 1 FROM compactions WHERE compaction_id = NEW.last_compaction_id AND status = 'committed'
)
BEGIN
    SELECT RAISE(ABORT, 'current compaction must be committed');
END;

CREATE TRIGGER inserted_current_compaction_must_be_committed BEFORE INSERT ON context_state
WHEN NEW.last_compaction_id IS NOT NULL AND NOT EXISTS (
    SELECT 1 FROM compactions WHERE compaction_id = NEW.last_compaction_id AND status = 'committed'
)
BEGIN
    SELECT RAISE(ABORT, 'current compaction must be committed');
END;

COMMIT;
"""


class ContextConflictError(ValueError):
    """A stale handler cannot replace a newer durable context head."""


@dataclass(frozen=True)
class ContextHead:
    context_id: str
    revision: int
    checkpoint_generation: str
    handler_id: str
    round: int
    compress_threshold: int
    current_summary_id: str | None
    last_compaction_id: str | None
    handler_state: dict[str, Any]


def is_durable_pointer(value: Any) -> bool:
    return isinstance(value, dict) and value.get('format') == 'angelus.context' and type(value.get('format_version')) is int and value.get('format_version') == 1 and value.get('storage') == 'sqlite'


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'), default=lambda item: asdict(item) if is_dataclass(item) else (_ for _ in ()).throw(TypeError('not JSON serializable')))


class DurableContextStore:
    """Storage-only port; no model, Agent or runtime recovery is owned here."""
    def __init__(self, database: Path, context_id: str | None = None):
        self.database=Path(database)
        self.context_id=context_id

    @classmethod
    def from_pointer(cls, checkpoint: Path, pointer: dict | None = None):
        pointer=pointer if pointer is not None else json.loads(checkpoint.read_text(encoding='utf-8'))
        if not is_durable_pointer(pointer):raise ValueError('unsupported durable context format')
        name=pointer.get('database')
        if not isinstance(name,str) or not name or name in {'.','..'} or '/' in name or '\\' in name:
            raise ValueError('unsafe context database reference')
        database=checkpoint.with_name(name)
        if database.is_symlink():raise ValueError('context database must not be a symbolic link')
        identity=pointer.get('context_id')
        if not isinstance(identity,str) or not identity:raise ValueError('missing context identity')
        store=cls(database,identity)
        store.head()  # Missing/corrupt databases are never created by a read.
        return store

    @contextmanager
    def connection(self, *, write=False, busy_timeout=CONTEXT_ARCHIVE_BUSY_TIMEOUT_MS) -> Iterator[sqlite3.Connection]:
        """Open one connection with the pragmas every reader or writer shares.

        Args:
            write: Open a read-write connection instead of a ``mode=ro`` one.
            busy_timeout: Cross-process wait budget in milliseconds. Routine
                writes pass ``CONTEXT_WRITE_BUSY_TIMEOUT_MS``; provisioning and
                reconciliation keep ``CONTEXT_ARCHIVE_BUSY_TIMEOUT_MS``.
        """
        budget=max(0,int(busy_timeout))
        if write:
            connection=sqlite3.connect(self.database,timeout=budget/1000,isolation_level=None)
        else:
            connection=sqlite3.connect(self.database.resolve().as_uri()+'?mode=ro',uri=True,timeout=budget/1000,isolation_level=None)
        connection.row_factory=sqlite3.Row
        try:
            connection.execute('PRAGMA foreign_keys=ON')
            connection.execute(f'PRAGMA busy_timeout={budget}')
            if write:connection.execute('PRAGMA synchronous=FULL')
            yield connection
        finally:connection.close()

    @contextmanager
    def _write_transaction(self, *, busy_timeout=CONTEXT_WRITE_BUSY_TIMEOUT_MS) -> Iterator[sqlite3.Connection]:
        """Enter the single durable writer path every mutation shares.

        The process-local ``checkpoint_lock`` and the cross-process SQLite
        write lock therefore always cover the same read-modify-write region,
        acquired in that order: lock, then ``BEGIN IMMEDIATE``. The
        transaction commits when the block completes and rolls back on any
        exception.

        Args:
            busy_timeout: Cross-process wait budget for ``BEGIN IMMEDIATE``.
        """
        with checkpoint_lock(self.database),self.connection(write=True,busy_timeout=busy_timeout) as connection:
            connection.execute('BEGIN IMMEDIATE')
            try:
                yield connection
            except BaseException:
                connection.rollback();raise
            connection.commit()

    def initialize(self):
        # Schema provisioning is the one write entry that cannot use
        # ``_write_transaction``: it sets ``journal_mode=WAL`` and then runs
        # the schema script, which carries its own BEGIN IMMEDIATE ... COMMIT.
        # It still takes ``checkpoint_lock`` so it never races a writer.
        self.database.parent.mkdir(parents=True,exist_ok=True)
        with checkpoint_lock(self.database),self.connection(write=True,busy_timeout=CONTEXT_ARCHIVE_BUSY_TIMEOUT_MS) as connection:
            tables={row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if tables:
                if 'context_state' not in tables or connection.execute('PRAGMA user_version').fetchone()[0]!=1:
                    raise ValueError('existing database requires an explicit format conversion')
                return
            connection.execute('PRAGMA journal_mode=WAL')
            connection.execute('PRAGMA synchronous=FULL')
            connection.executescript(CONTEXT_SCHEMA)

    def _head(self, connection) -> ContextHead:
        row=connection.execute('SELECT * FROM context_state WHERE singleton=1').fetchone()
        if row is None:raise ValueError('missing durable context head')
        if self.context_id is not None and row['context_id']!=self.context_id:raise ValueError('context identity mismatch')
        return ContextHead(row['context_id'],row['revision'],row['checkpoint_generation'],row['handler_id'],row['round'],row['compress_threshold'],row['current_summary_id'],row['last_compaction_id'],json.loads(row['handler_state_json']))

    def head(self) -> ContextHead:
        with self.connection() as connection:
            if connection.execute('PRAGMA user_version').fetchone()[0]!=1:raise ValueError('unsupported context database version')
            return self._head(connection)

    @staticmethod
    def _summary(connection, identity):
        row=connection.execute('SELECT * FROM summaries WHERE summary_id=:identity', {'identity': identity}).fetchone()
        if row is None:raise ValueError('missing referenced summary')
        return {'kind':'summary','item_id':row['summary_id'],'timeline':row['timeline'],'abstract':row['abstract'],
                'source_item_ids':json.loads(row['source_item_ids_json']),'source_timeline':json.loads(row['source_timelines_json']),
                'source_result_ids':json.loads(row['source_result_ids_json'])}

    @staticmethod
    def _put_summary(connection, summary, origin):
        ids=summary['source_item_ids'];timelines=summary['source_timeline'];results=summary['source_result_ids']
        if not all(isinstance(v,str) and v for v in [summary['item_id'],*ids,*results]):raise ValueError('invalid summary source identity')
        if len(ids)!=len(timelines) or any(isinstance(v,bool) or not isinstance(v,int) or v<0 for v in timelines):raise ValueError('invalid summary provenance')
        old=connection.execute('SELECT summary_id FROM summaries WHERE summary_id=:value0', {'value0': summary['item_id']}).fetchone()
        if old:
            if DurableContextStore._summary(connection,summary['item_id'])!=summary:raise ValueError('summary identity is immutable')
            return
        connection.execute('INSERT INTO summaries(summary_id,timeline,abstract,source_item_ids_json,source_timelines_json,source_result_ids_json,origin,created_at) VALUES(:summary_id,:timeline,:abstract,:source_item_ids_json,:source_timelines_json,:source_result_ids_json,:origin,:created_at)', {'summary_id': summary['item_id'], 'timeline': summary['timeline'], 'abstract': summary['abstract'], 'source_item_ids_json': _json(ids), 'source_timelines_json': _json(timelines), 'source_result_ids_json': _json(results), 'origin': origin, 'created_at': time.time()})

    def metadata(self) -> dict[str, Any]:
        with self.connection() as connection:
            connection.execute('BEGIN')
            head=self._head(connection)
            abstract=self._summary(connection,head.current_summary_id) if head.current_summary_id else None
            return {'context_id':head.context_id,'revision':head.revision,'checkpoint_generation':head.checkpoint_generation,
                    'round':head.round,'compress_threshold':head.compress_threshold,'abstract':abstract,
                    'last_compaction_id':head.last_compaction_id,**head.handler_state}

    def load_snapshot(self):
        with self.connection() as connection:
            connection.execute('BEGIN')
            head=self._head(connection)
            summary=self._summary(connection,head.current_summary_id) if head.current_summary_id else None
            messages=[json.loads(row[0]) for row in connection.execute('SELECT payload FROM messages ORDER BY timeline')]
            ids={call['result_id'] for item in messages for call in item.get('tool_calls',[]) if call.get('result_id')}
            results={}
            for identity in ids:
                row=connection.execute('SELECT payload FROM tool_results WHERE result_id=:identity', {'identity': identity}).fetchone()
                if row is None:raise ValueError('dangling tool result')
                results[identity]=json.loads(row[0])
            maximum=connection.execute('SELECT COALESCE(MAX(timeline),0) FROM archive').fetchone()[0]
            return head,summary,messages,results,maximum

    def save_context(self, *, expected_revision, context_id, generation, handler_id, round, threshold,
                     summary, messages, archive, results, handler_state, compaction_id=None, replace_active=False, new_compaction=None):
        self.initialize()
        with self._write_transaction() as connection:
            try:
                exists=connection.execute('SELECT 1 FROM context_state').fetchone()
                head=self._head(connection) if exists else None
                if compaction_id and head is not None and head.context_id==context_id:
                    committed=connection.execute('SELECT status,output_summary_id FROM compactions WHERE compaction_id=:identity',{'identity':compaction_id}).fetchone()
                    if committed is not None and committed['status']=='committed':
                        if summary is None or summary['item_id']!=committed['output_summary_id']:raise ValueError('committed compaction identity mismatch')
                        connection.rollback();return head
                if (head is not None and (head.context_id!=context_id or head.revision!=expected_revision)) or (head is None and expected_revision is not None):
                    raise ContextConflictError('context revision changed; reload before saving')
                compaction=None
                if compaction_id:
                    compaction=connection.execute('SELECT * FROM compactions WHERE compaction_id=:compaction_id', {'compaction_id': compaction_id}).fetchone()
                    if compaction is None or compaction['status']!='generated':raise ValueError('compaction is not generated')
                    if head.revision!=compaction['base_revision'] or head.checkpoint_generation!=compaction['base_checkpoint_generation']:
                        raise ContextConflictError('compaction source has changed')
                    if summary is None or summary['item_id']!=compaction['output_summary_id']:raise ValueError('compaction summary mismatch')
                    boundary=json.loads(compaction['boundary_json'])
                    for item in boundary['archive']:
                        stored=connection.execute('SELECT payload FROM messages WHERE timeline=:value0', {'value0': item['timeline']}).fetchone()
                        if stored is None or json.loads(stored[0])['item_id']!=item['item_id']:raise ContextConflictError('compaction boundary has changed')
                    if {timeline for timeline,_ in archive}!={item['timeline'] for item in boundary['archive']}:
                        raise ValueError('archive does not match compaction boundary')
                if replace_active:connection.execute('DELETE FROM messages')
                for identity,payload in results:connection.execute('INSERT OR REPLACE INTO tool_results(result_id,payload) VALUES(:result_id,:payload)', {'result_id': identity, 'payload': payload})
                for timeline,payload in messages:
                    decoded=json.loads(payload)
                    for call in decoded.get('tool_calls',[]):
                        identity=call.get('result_id')
                        if identity and connection.execute('SELECT 1 FROM tool_results WHERE result_id=:identity', {'identity': identity}).fetchone() is None:raise ValueError('dangling tool result')
                    connection.execute('INSERT OR REPLACE INTO messages(timeline,payload) VALUES(:timeline,:payload)', {'timeline': timeline, 'payload': payload})
                for timeline,payload in archive:
                    connection.execute('INSERT OR REPLACE INTO archive(timeline,payload) VALUES(:timeline,:payload)', {'timeline': timeline, 'payload': payload})
                    connection.execute('DELETE FROM messages WHERE timeline=:timeline', {'timeline': timeline})
                if summary:self._put_summary(connection,summary,'compaction' if compaction else 'context_edit')
                last=compaction_id or (head.last_compaction_id if head else None)
                if compaction:
                    connection.execute("UPDATE compactions SET status='committed',committed_checkpoint_generation=:committed_checkpoint_generation,committed_at=:committed_at,finished_at=:finished_at WHERE compaction_id=:compaction_id", {'committed_checkpoint_generation': generation, 'committed_at': time.time(), 'finished_at': time.time(), 'compaction_id': compaction_id})
                revision=head.revision+1 if head else 0
                connection.execute('INSERT OR REPLACE INTO context_state(singleton,context_id,revision,checkpoint_generation,handler_id,round,compress_threshold,current_summary_id,last_compaction_id,handler_state_json,updated_at) VALUES(1,:context_id,:revision,:checkpoint_generation,:handler_id,:round,:compress_threshold,:current_summary_id,:last_compaction_id,:handler_state_json,:updated_at)', {'context_id': context_id, 'revision': revision, 'checkpoint_generation': generation, 'handler_id': handler_id, 'round': round, 'compress_threshold': threshold, 'current_summary_id': summary['item_id'] if summary else None, 'last_compaction_id': last, 'handler_state_json': _json(handler_state), 'updated_at': time.time()})
                if new_compaction:
                    identity,plan,boundary,execution_id,trigger=new_compaction
                    connection.execute('INSERT INTO compactions(compaction_id,execution_id,handler_id,trigger_kind,round,status,base_revision,base_checkpoint_generation,base_summary_id,plan_json,boundary_json,started_at) VALUES(:compaction_id,:execution_id,:handler_id,:trigger_kind,:round,:status,:base_revision,:base_checkpoint_generation,:base_summary_id,:plan_json,:boundary_json,:started_at)', {'compaction_id': identity, 'execution_id': execution_id, 'handler_id': handler_id, 'trigger_kind': trigger, 'round': plan['round'], 'status': 'started', 'base_revision': revision, 'base_checkpoint_generation': generation, 'base_summary_id': summary['item_id'] if summary else None, 'plan_json': _json(plan), 'boundary_json': _json(boundary), 'started_at': time.time()})
                connection.commit()
                self.context_id=context_id
                return self._head(connection)
            except BaseException:
                connection.rollback();raise

    def begin_compaction(self, plan, boundary, execution_id=None, trigger='manual', expected_revision=None):
        identity=uuid4().hex
        with self._write_transaction() as connection:
            head=self._head(connection)
            if expected_revision is not None and head.revision!=expected_revision:raise ContextConflictError('compaction source changed')
            connection.execute('INSERT INTO compactions(compaction_id,execution_id,handler_id,trigger_kind,round,status,base_revision,base_checkpoint_generation,base_summary_id,plan_json,boundary_json,started_at) VALUES(:compaction_id,:execution_id,:handler_id,:trigger_kind,:round,:status,:base_revision,:base_checkpoint_generation,:base_summary_id,:plan_json,:boundary_json,:started_at)', {'compaction_id': identity, 'execution_id': execution_id, 'handler_id': head.handler_id, 'trigger_kind': trigger, 'round': plan['round'], 'status': 'started', 'base_revision': head.revision, 'base_checkpoint_generation': head.checkpoint_generation, 'base_summary_id': head.current_summary_id, 'plan_json': _json(plan), 'boundary_json': _json(boundary), 'started_at': time.time()})
            return identity

    def begin_attempt(self, identity, request, backend, *, logical=False):
        attempt=uuid4().hex
        with self._write_transaction() as connection:
            row=connection.execute('SELECT status FROM compactions WHERE compaction_id=:identity', {'identity': identity}).fetchone()
            if row is None or row[0]!='started':raise ValueError('compaction is not started')
            ordinal=connection.execute('SELECT COALESCE(MAX(ordinal),0)+1 FROM compaction_attempts WHERE compaction_id=:identity', {'identity': identity}).fetchone()[0]
            connection.execute('INSERT INTO compaction_attempts(attempt_id,compaction_id,ordinal,status,provider,backend_name,model,request_json,started_at) VALUES(:attempt_id,:compaction_id,:ordinal,:status,:provider,:backend_name,:model,:request_json,:started_at)', {'attempt_id': attempt, 'compaction_id': identity, 'ordinal': ordinal, 'status': 'started', 'provider': backend.provider, 'backend_name': backend.name, 'model': request.model, 'request_json': _json({**request.to_dict(), **({'_observation': 'logical_fetch'} if logical else {})}), 'started_at': time.time()})
            return attempt

    def finish_attempt(self, identity, *, raw_response=None, usage=None, error=None, status=None):
        with self._write_transaction() as connection:
            row=connection.execute('SELECT status,started_at FROM compaction_attempts WHERE attempt_id=:identity', {'identity': identity}).fetchone()
            if row is None:raise ValueError('unknown compaction attempt')
            if row[0]!='started':connection.rollback();return
            now=time.time()
            connection.execute('UPDATE compaction_attempts SET status=:status,raw_response=:raw_response,usage_json=:usage_json,error_json=:error_json,finished_at=:finished_at,duration_ms=:duration_ms WHERE attempt_id=:attempt_id', {'status': status or ('failed' if error else 'succeeded'), 'raw_response': raw_response, 'usage_json': _json(usage) if usage is not None else None, 'error_json': _json(error) if error else None, 'finished_at': now, 'duration_ms': (now - row[1]) * 1000, 'attempt_id': identity})

    def generated(self, identity, attempt, summary):
        with self._write_transaction() as connection:
            row=connection.execute('SELECT status,compaction_id FROM compaction_attempts WHERE attempt_id=:attempt', {'attempt': attempt}).fetchone()
            if row is None or row[0]!='succeeded' or row[1]!=identity:raise ValueError('summary attempt mismatch')
            existing=connection.execute('SELECT status,output_summary_id,output_attempt_id FROM compactions WHERE compaction_id=:identity',{'identity':identity}).fetchone()
            if existing is not None and existing['status'] in {'generated','committed'}:
                if existing['output_summary_id']!=summary['item_id'] or existing['output_attempt_id']!=attempt:raise ValueError('compaction output is immutable')
                if self._summary(connection,summary['item_id'])!=summary:raise ValueError('summary is immutable')
                connection.rollback();return
            self._put_summary(connection,summary,'compaction')
            changed=connection.execute("UPDATE compactions SET status='generated',output_summary_id=:output_summary_id,output_attempt_id=:output_attempt_id,generated_at=:generated_at WHERE compaction_id=:compaction_id AND status='started'", {'output_summary_id': summary['item_id'], 'output_attempt_id': attempt, 'generated_at': time.time(), 'compaction_id': identity}).rowcount
            if changed!=1:raise ValueError('compaction is not started')

    def terminate(self, identity, status, error=None):
        if status not in {'failed','cancelled','interrupted','superseded'}:raise ValueError('invalid terminal status')
        with self._write_transaction() as connection:
            connection.execute("UPDATE compactions SET status=:status,error_json=:error_json,finished_at=:finished_at WHERE compaction_id=:compaction_id AND status IN ('started','generated')", {'status': status, 'error_json': _json(error) if error else None, 'finished_at': time.time(), 'compaction_id': identity})

    def reconcile(self, execution_ids):
        """Only a runtime owner that confirmed these executions dead may call."""
        with self._write_transaction(busy_timeout=CONTEXT_ARCHIVE_BUSY_TIMEOUT_MS) as connection:
            for execution_id in execution_ids:
                connection.execute("UPDATE compaction_attempts SET status='interrupted',finished_at=:finished_at WHERE status='started' AND compaction_id IN (SELECT compaction_id FROM compactions WHERE execution_id=:execution_id)", {'finished_at': time.time(), 'execution_id': execution_id})
                connection.execute("UPDATE compactions SET status='interrupted',finished_at=:finished_at WHERE execution_id=:execution_id AND status IN ('started','generated')", {'finished_at': time.time(), 'execution_id': execution_id})

    @staticmethod
    def _record(row):
        value=dict(row)
        for key in list(value):
            if key.endswith('_json'):
                raw=value.pop(key);value[key[:-5]]=json.loads(raw) if raw is not None else None
        return value

    def list_compactions(self, *, before=None, limit=50):
        limit=max(1,min(int(limit),200))
        with self.connection() as connection:
            rows=connection.execute('SELECT compaction_id,status,execution_id,round,started_at,finished_at,output_summary_id FROM compactions WHERE (:before IS NULL OR rowid < :before) ORDER BY rowid DESC LIMIT :value2', {'before': before, 'value2': limit + 1}).fetchall()
            page=[dict(row) for row in rows[:limit]]
            cursor=connection.execute('SELECT rowid FROM compactions WHERE compaction_id=:value0', {'value0': page[-1]['compaction_id']}).fetchone()[0] if page else None
            return {'compactions':page,'next_before':cursor if len(rows)>limit else None,'has_more':len(rows)>limit}

    def get_compaction(self, identity):
        with self.connection() as connection:
            connection.execute('BEGIN')
            row=connection.execute('SELECT * FROM compactions WHERE compaction_id=:identity', {'identity': identity}).fetchone()
            if row is None:raise KeyError('unknown compaction')
            result=self._record(row)
            result['summary']=self._summary(connection,row['output_summary_id']) if row['output_summary_id'] else None
            result['attempts']=[self._record(item) for item in connection.execute('SELECT * FROM compaction_attempts WHERE compaction_id=:identity ORDER BY ordinal', {'identity': identity})]
            return result


def read_context_metadata(checkpoint: Path) -> dict:
    """Resolve canonical metadata for new pointers; legacy readers stay explicit."""
    pointer=json.loads(checkpoint.read_text(encoding='utf-8'))
    if not isinstance(pointer,dict):raise ValueError('context pointer must be an object')
    if 'format' in pointer and not is_durable_pointer(pointer):raise ValueError('unsupported context pointer version')
    if is_durable_pointer(pointer):
        return {**pointer,**DurableContextStore.from_pointer(checkpoint,pointer).metadata()}
    return pointer
