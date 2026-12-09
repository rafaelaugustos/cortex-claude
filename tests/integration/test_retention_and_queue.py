import hashlib
import json
import time

import numpy as np
from cortex_claude.learning.extraction import Observation
from cortex_claude.learning.metrics import ingest_transcript, usage_summary
from cortex_claude.learning.projects import add_note, project_context, refresh_project
from cortex_claude.learning.retention import DAY, RetentionPolicy, maintain_archive, maintain_learning, manage, touch
from cortex_claude.learning.store import LearningStore
from cortex_claude.learning.tasks import save_task
from cortex_claude.models.memory import Memory
from cortex_claude.reliability import backups, queue
from cortex_claude.reliability.queue_db import connect, import_files
from cortex_claude.storage.database import StorageManager
from cortex_claude.storage.memory_repo import MemoryRepository


def test_disuse_grace_revival_pin_and_physical_removal(tmp_path):
    policy = RetentionPolicy()
    home = tmp_path / 'home'
    now = time.time()
    with LearningStore(home) as store:
        def learn(key, explicit=False):
            return store.observe(Observation('Use a distinct ' + key + ' formatter', key, 'context', key, explicit=explicit), str(tmp_path), 's')['id']
        unused, revived, pinned, explicit = learn('one'), learn('two'), learn('three'), learn('four', True)
        with store.conn:
            store.conn.execute('UPDATE lessons SET updated_at=?', (now - 200*DAY,))
        manage(home, 'pin', 'lesson', pinned)
        assert maintain_learning(store, policy, now) == {'retired': 2, 'purged': 0}
        assert maintain_learning(store, policy, now + 29*DAY)['purged'] == 0
        assert revived not in store.context('two formatter', str(tmp_path), delivered=False)['ids']
        assert {i['id'] for i in manage(home, 'list')['items']} == {unused, revived}
        manage(home, 'revive', 'lesson', revived)
        with store.conn:
            touch(store.conn, 'lesson', revived, now+DAY)
            touch(store.conn, 'lesson', revived, now+DAY+1)
        assert store.conn.execute("SELECT uses FROM memory_use WHERE id=?", (revived,)).fetchone()[0] == 2
        assert maintain_learning(store, policy, now+30*DAY) == {'retired': 0, 'purged': 1}
        assert store.conn.execute('SELECT 1 FROM lessons_fts WHERE lesson_id=?',(unused,)).fetchone() is None
        assert {r[0] for r in store.conn.execute('SELECT id FROM lessons')} == {revived,pinned,explicit}
        assert store.conn.execute('SELECT COUNT(*) FROM evidence WHERE lesson_id=?',(revived,)).fetchone()[0] == 1


def test_task_revival_does_not_validate_changed_sources(tmp_path):
    from cortex_claude.learning.tasks import handle_task
    home, now = tmp_path/'home', time.time()
    (tmp_path/'work.py').write_text('original')
    with LearningStore(home) as store:
        ident = save_task(store, str(tmp_path), 's', title='Recover work', summary='Original goal',
                          next_step='Check diff', dependencies=['work.py'])['id']
        (tmp_path/'work.py').write_text('changed')
        policy = RetentionPolicy()
        assert maintain_learning(store, policy, now+15*DAY)['retired'] == 1
        assert handle_task(store, str(tmp_path), 'resume', ident)['needs_review']
        assert not manage(home, 'list')['items']


def test_archive_retirement_removes_only_derived_records_and_respects_recall(tmp_path):
    storage, repo = StorageManager(tmp_path), MemoryRepository()
    now, policy = time.time(), RetentionPolicy()
    try:
        conn = storage.get_database('global')
        for ident in ('expired','used','pinned'):
            old = int((now-200*DAY)*1000)
            repo.save(conn, Memory(id=ident, content='Archive '+ident, scope='global', accessed_at=old,updated_at=old), np.zeros(384,dtype=np.float32))
            conn.execute("INSERT INTO facts(id,subject,relation,object,source_memory_id,scope,created_at) VALUES(?,?,'says','example',?,'global',1)", (ident,ident,ident))
        conn.commit()
        manage(tmp_path,'pin','archive','pinned','global')
        assert maintain_archive(conn, policy, now) == {'retired': 2, 'purged': 0}
        repo.touch_delivered(conn,['used','used'])
        assert maintain_archive(conn, policy, now+31*DAY) == {'retired': 0, 'purged': 1}
        assert conn.execute("SELECT access_count FROM memories WHERE id='used'").fetchone()[0] == 1
        assert {r[0] for r in conn.execute('SELECT id FROM facts')} == {'used','pinned'}
        assert {r[0] for r in conn.execute('SELECT id FROM memory_vectors')} == {'used','pinned'}
        assert conn.execute('PRAGMA foreign_key_check').fetchall() == []
    finally:
        storage.close_all()


def test_project_notes_beyond_twenty_are_searchable_and_checked(tmp_path):
    (tmp_path/'pyproject.toml').write_text('[project]\nname="sample"')
    (tmp_path/'rules.txt').write_text('evidence')
    with LearningStore(tmp_path/'db') as store:
        refresh_project(store,str(tmp_path))
        for i in range(31):
            add_note(store,str(tmp_path),'decisions',f'Invoices use protocol version{i} for compatibility.', ['rules.txt'])
        assert 'version0 ' in project_context(store, 'Explain version0', str(tmp_path), None)['line']
        (tmp_path/'rules.txt').write_text('revised')
        result = project_context(store, 'Explain version0', str(tmp_path), None)
        assert not result or 'version0 ' not in result['line']


def test_legacy_queue_restart_coalesces_only_source_work_and_preserves_receipts(tmp_path):
    root = tmp_path/'recovery'
    for name in ('receipts','pending'):
        (root/name).mkdir(parents=True)
    ids = [hashlib.sha256(str(i).encode()).hexdigest() for i in range(7)]
    jobs = ['refresh_project','index_code','refresh_project','save','refresh_project','refresh_project','index_project']
    for i,action in enumerate(jobs):
        (root/'pending'/f'{ids[i]}.json').write_text(json.dumps(dict(id=ids[i],kind='daemon',payload={'action':action,'cwd':'fixture'},created_at=i,attempts=0,next_attempt=0,error=None)))
    (root/'receipts'/f'{ids[6]}.json').write_text(json.dumps({'id':ids[6],'completed_at':time.time()}))
    with connect(tmp_path) as conn:
        assert import_files(tmp_path,conn,'pending',2)==2
    assert queue.migrate(tmp_path)['coalesced']==2
    assert queue.migrate(tmp_path)['coalesced']==0
    assert queue.stats(tmp_path)['pending']==6
    assert not queue.acknowledged(tmp_path,ids[0])
    def fail(_):
        raise ValueError('retry')
    assert queue.drain(tmp_path,fail)['errors']==1
    assert not queue.acknowledged(tmp_path,ids[0])
    queue.retry(tmp_path)
    # Snapshot and restore include aliased jobs as well as the prior receipt.
    snap=backups.create(tmp_path)
    restored = tmp_path.with_name(tmp_path.name+'-restore')
    backups.restore(tmp_path,snap['id'],restored)
    seen=[]
    queue.drain(restored,lambda j:seen.append(j['payload']['action']))
    assert seen==['index_code','refresh_project','save','refresh_project']
    assert all(queue.acknowledged(restored,i) for i in ids)
    assert queue.stats(restored)['pending']==0


def test_codex_provider_counts_are_disjoint_and_replays_do_not_add_again(tmp_path):
    path=tmp_path/'rollout.jsonl'
    def row(i,c,o,w):
        return {'type':'event_msg','payload':{'type':'token_count','info':{'total_token_usage':{
            'input_tokens':i,'cached_input_tokens':c,'cache_write_input_tokens':w,'output_tokens':o,'reasoning_output_tokens':3}}}}
    records=[{'type':'session_meta','payload':{'id':'one'}},row(100,70,10,5),row(200,145,22,10),row(200,145,22,10)]
    path.write_text(''.join(json.dumps(r)+'\n' for r in records))
    with LearningStore(tmp_path/'home') as store:
        assert ingest_transcript(store.conn,'codex:wrong',path)['status']=='session-mismatch'
        for _ in range(2):
            assert ingest_transcript(store.conn,'codex:one',path)['status']=='complete'
        path.rename(tmp_path/'old.jsonl')
        path.write_text(''.join(json.dumps(r)+'\n' for r in records[:2]))
        ingest_transcript(store.conn,'codex:one',path)
        u=usage_summary(store.conn)['by_client']['codex']
        assert [u[k] for k in ('sessions','input_tokens','output_tokens','cache_read_tokens','cache_creation_tokens')]==[1,45,22,145,10]


def test_retrieval_filters_dormant_before_top_k(tmp_path):
    storage = StorageManager(tmp_path)
    try:
        conn = storage.get_database('global')
        repo = MemoryRepository()
        vector = np.zeros(384, dtype=np.float32)
        for i in range(12):
            ident = str(i)
            item_vector = vector.copy()
            item_vector[0] = i
            repo.save(conn, Memory(id=ident, content='matching subject', scope='global'), item_vector)
            if i < 11:
                conn.execute('INSERT INTO archive_retention(memory_id,dormant_at) VALUES(?,1)', (ident,))
        conn.commit()
        assert repo.search_by_vector(conn,vector,1,active_only=True)[0][0] == '11'
        assert repo.search_fts(conn,'matching',1,active_only=True) == ['11']
        assert repo.search_by_vector(conn,vector,1)[0][0] == '0'
    finally:
        storage.close_all()
