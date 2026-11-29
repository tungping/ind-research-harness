"""Public saved ingestion, staging-only linkage and subprocess CLI regressions."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from datetime import datetime
from pathlib import Path

import pytest

from irh.application.saved_content_ingest import SavedContentRejected, ingest_saved_content
from irh.application.workspace import init_workspace
from irh.domain.common import WorkspaceMode
from irh.infrastructure.artifacts.store import ArtifactStore

ROOT = Path(__file__).resolve().parents[2]
ARTICLE = (ROOT / "tests/fixtures/saved_content_ingestion/article.html").read_bytes()


@pytest.fixture
def inputs(tmp_path):
    workspace = tmp_path / "workspace"
    init_workspace(workspace, mode=WorkspaceMode.FIXTURE)
    data = tmp_path / "data"
    data.mkdir()
    (data / "article.html").write_bytes(ARTICLE)
    manifest = {"schema": "irh.saved-content-ingestion.v1", "manifest_id": "saved-fixture",
                "documents": [{"document_id": "fixture-article", "path": "article.html",
                    "identity_key": "fixture-publisher:article", "publisher": "FixtureCo",
                    "url": "https://example.invalid/article", "content_type": "text/html",
                    "document_role": "article", "captured_at": "2026-10-03T09:00:00+08:00",
                    "expected_raw_sha256": hashlib.sha256(ARTICLE).hexdigest(), "synthetic": True}]}
    path = data / "manifest.json"
    path.write_text(json.dumps(manifest))
    return workspace, path, manifest


def persist(path, manifest):
    path.write_text(json.dumps(manifest))


def db(workspace):
    return sqlite3.connect((workspace / "state.sqlite3").as_uri() + "?mode=ro", uri=True)


def protected(workspace):
    with db(workspace) as connection:
        names = [r[0] for r in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        return {name: connection.execute('SELECT * FROM "' + name + '"').fetchall()
                for name in names if name not in {"sources", "source_snapshots", "observations", "artifacts"}}


def test_article_full_linkage_body_temporal_and_no_research(inputs):
    workspace, path, _ = inputs
    original = protected(workspace)
    result = ingest_saved_content(workspace, path)
    item = result["items"][0]
    assert item["status"] == "fresh"
    assert item["fields"]["title"]["value"] == "FixtureCo expands memory capacity"
    assert item["published_temporal"]["normalized_value"] == "2026-10-01"
    assert item["published_temporal"]["precision"] == "day"
    assert item["acquired_at"] == "2026-10-03T01:00:00+00:00"
    assert datetime.fromisoformat(item["available_at"]) >= datetime.fromisoformat(item["acquired_at"])
    store = ArtifactStore(workspace)
    assert store.retrieve(item["raw_hash"]) == ARTICLE
    body = store.retrieve(item["body_hash"]).decode()
    assert "expand memory capacity by 20 percent in 2027" in body
    assert body.endswith("This final paragraph records the implementation caveat.")
    assert "Navigation" not in body and "Related story" not in body and "Footer" not in body
    with db(workspace) as connection:
        assert connection.execute('SELECT source_id,raw_hash,normalized_hash FROM source_snapshots WHERE snapshot_id=?',
                                  (item["snapshot_id"],)).fetchone() == (item["source_id"], item["raw_hash"], item["body_hash"])
        assert connection.execute('SELECT snapshot_id,text_hash FROM observations WHERE observation_id=?',
                                  (item["observation_ids"][0],)).fetchone() == (item["snapshot_id"], item["body_hash"])
    assert protected(workspace) == original


def test_reused_then_updated_keeps_old_versions(inputs):
    workspace, path, manifest = inputs
    first = ingest_saved_content(workspace, path)["items"][0]
    manifest["documents"][0]["captured_at"] = "2026-10-04T01:00:00+00:00"
    persist(path, manifest)
    again = ingest_saved_content(workspace, path)["items"][0]
    assert again["disposition"] == "reused"
    assert again["snapshot_id"] == first["snapshot_id"]
    assert again["observation_ids"] == first["observation_ids"]
    assert again["acquired_at"] == first["acquired_at"]
    updated = ARTICLE.replace(b"20 percent", b"25 percent")
    (path.parent / "article.html").write_bytes(updated)
    manifest["documents"][0]["expected_raw_sha256"] = hashlib.sha256(updated).hexdigest()
    persist(path, manifest)
    third = ingest_saved_content(workspace, path)["items"][0]
    assert third["disposition"] == "updated" and third["snapshot_id"] != first["snapshot_id"]
    assert ArtifactStore(workspace).retrieve(first["raw_hash"]) == ARTICLE
    with db(workspace) as connection:
        assert connection.execute('SELECT COUNT(*) FROM source_snapshots').fetchone()[0] == 2
        assert connection.execute('SELECT COUNT(*) FROM observations').fetchone()[0] == 2


@pytest.mark.parametrize('content,role,media', [
    (b'<main><h1>Listing</h1><a href="https://example.invalid/child">Candidate</a></main>', 'listing', 'text/html'),
    (b'<rss><channel><title>Feed</title><item><description>Only summary</description><link>https://example.invalid/child</link></item></channel></rss>', 'article', 'application/rss+xml'),
    (b'<article><h1>Empty</h1></article>', 'article', 'text/html'),
])
def test_raw_only_not_full_article_observation_and_listing_reuse(inputs, content, role, media):
    workspace, path, manifest = inputs
    item = manifest["documents"][0]
    item.update(document_role=role, content_type=media, expected_raw_sha256=hashlib.sha256(content).hexdigest())
    (path.parent / "article.html").write_bytes(content)
    persist(path, manifest)
    result = ingest_saved_content(workspace, path)["items"][0]
    assert result["status"] == "partial" and result["body_hash"] is None
    assert result["observation_ids"] == []
    assert ArtifactStore(workspace).retrieve(result["raw_hash"]) == content
    if media == 'application/rss+xml':
        assert result['document_role'] == 'listing'
        assert result['fields']['title']['value'] == 'Feed'
        assert result['candidate_links'][0]['url'] == 'https://example.invalid/child'
    item["captured_at"] = "2026-10-05T00:00:00+00:00"
    persist(path, manifest)
    assert ingest_saved_content(workspace, path)["items"][0]["disposition"] == "reused"


@pytest.mark.parametrize('date,expected', [('', 'UNKNOWN'), ('2026-02-30', 'UNKNOWN'), ('2026-10', '2026-10')])
def test_missing_invalid_or_coarse_date_not_current_time(inputs, date, expected):
    workspace, path, manifest = inputs
    raw = ARTICLE.replace(b'content="2026-10-01"', ('content="' + date + '"').encode())
    (path.parent / 'article.html').write_bytes(raw)
    manifest['documents'][0]['expected_raw_sha256'] = hashlib.sha256(raw).hexdigest()
    persist(path, manifest)
    item = ingest_saved_content(workspace, path)['items'][0]
    assert item['published_temporal']['normalized_value'] == expected
    assert item['published_temporal']['raw_text'] == (date or 'UNKNOWN')
    assert item['body_hash'] is not None and len(item['observation_ids']) == 1


@pytest.mark.parametrize('change', ['hash', 'missing', 'traversal', 'malformed', 'unsupported', 'url'])
def test_batch_rejection_has_no_half_group_or_dangling_artifact(inputs, change):
    workspace, path, manifest = inputs
    original = protected(workspace)
    bad = dict(manifest['documents'][0], document_id='bad')
    if change == 'hash':
        bad['expected_raw_sha256'] = '0' * 64
    if change == 'missing':
        bad['path'] = 'missing.html'
    if change == 'traversal':
        bad['path'] = '../article.html'
    if change == 'unsupported':
        bad['content_type'] = 'application/pdf'
    if change == 'url':
        bad['url'] = 'https://example.invalid/wrong'
    if change == 'malformed':
        (path.parent / 'broken.xml').write_bytes(b'<rss><unclosed>')
        bad.update(path='broken.xml', content_type='application/xml', expected_raw_sha256=None)
    manifest['documents'].append(bad)
    persist(path, manifest)
    with pytest.raises(ValueError):
        ingest_saved_content(workspace, path)
    assert protected(workspace) == original
    with db(workspace) as connection:
        assert connection.execute('SELECT COUNT(*) FROM source_snapshots').fetchone()[0] == 0
        assert connection.execute('SELECT COUNT(*) FROM artifacts').fetchone()[0] == 0
    assert not list((workspace / 'artifacts/sha256').glob('*/*'))


def test_conflicting_publisher_does_not_reuse_identity(inputs):
    workspace, path, manifest = inputs
    ingest_saved_content(workspace, path)
    manifest['documents'][0]['publisher'] = 'Other publisher'
    persist(path, manifest)
    with pytest.raises(ValueError, match='identity conflict'):
        ingest_saved_content(workspace, path)
    with db(workspace) as connection:
        assert connection.execute('SELECT COUNT(*) FROM source_snapshots').fetchone()[0] == 1


def test_cli_subprocess_offline_and_rejection(inputs):
    workspace, path, manifest = inputs
    env = dict(os.environ, PYTHONPATH=str(ROOT / 'src'), PYTHONDONTWRITEBYTECODE='1')
    argv = [sys.executable, '-m', 'irh', '--workspace', str(workspace), 'ingest',
            '--saved-content', '--manifest', str(path), '--json']
    run = subprocess.run(argv, cwd=ROOT, env=env, capture_output=True, text=True, timeout=30, check=False)
    assert run.returncode == 0, run.stderr + run.stdout
    result = json.loads(run.stdout)
    assert result['items'][0]['fields']['body']['value'].endswith('implementation caveat.')
    assert result['research_started'] is False
    assert result['network_fetch_performed'] is False
    manifest['documents'][0]['expected_raw_sha256'] = '0' * 64
    persist(path, manifest)
    failed = subprocess.run(argv, cwd=ROOT, env=env, capture_output=True, text=True, timeout=30, check=False)
    assert failed.returncode == 20 and 'mismatch' in json.loads(failed.stdout)['message']
    rejected = json.loads(failed.stdout)
    assert rejected['status'] == 'rejected' and rejected['new_items_persisted'] is False
    assert rejected['items'][0]['status'] == 'rejected'


def test_artifact_failure_rolls_back_complete_batch_and_only_new_files(inputs, monkeypatch):
    workspace, path, _ = inputs
    actual = ArtifactStore.store_with_created
    calls = 0

    def fail_body(self, *args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError('injected body artifact failure')
        return actual(self, *args, **kwargs)

    monkeypatch.setattr(ArtifactStore, 'store_with_created', fail_body)
    with pytest.raises(SavedContentRejected, match='body artifact failure') as rejected:
        ingest_saved_content(workspace, path)
    assert rejected.value.result['new_items_persisted'] is False
    with db(workspace) as connection:
        for table in ('sources', 'source_snapshots', 'observations', 'artifacts'):
            assert connection.execute('SELECT COUNT(*) FROM ' + table).fetchone()[0] == 0
    assert not list((workspace / 'artifacts/sha256').glob('*/*'))


def test_same_text_from_two_publishers_has_separate_source_link_not_confirmation(inputs):
    workspace, path, manifest = inputs
    other = dict(manifest['documents'][0], document_id='other', publisher='OtherCo', identity_key='other:article')
    manifest['documents'].append(other)
    persist(path, manifest)
    result = ingest_saved_content(workspace, path)
    first, second = result['items']
    assert first['body_hash'] == second['body_hash']
    assert first['source_id'] != second['source_id']
    assert first['snapshot_id'] != second['snapshot_id']
    assert result['independent_confirmation'] == 'NOT_ESTABLISHED_BY_INGESTION'


def test_same_publisher_url_cannot_gain_second_identity_in_batch(inputs):
    workspace, path, manifest = inputs
    manifest['documents'].append(dict(manifest['documents'][0], document_id='other', identity_key='other'))
    persist(path, manifest)
    with pytest.raises(SavedContentRejected, match='different identity'):
        ingest_saved_content(workspace, path)
    with db(workspace) as connection:
        assert connection.execute('SELECT COUNT(*) FROM sources').fetchone()[0] == 0


def test_symlink_escape_and_unknown_field_are_rejected(inputs, tmp_path):
    workspace, path, manifest = inputs
    outside = tmp_path / 'outside.html'
    outside.write_bytes(ARTICLE)
    (path.parent / 'symlink.html').symlink_to(outside)
    manifest['documents'][0]['path'] = 'symlink.html'
    persist(path, manifest)
    with pytest.raises(SavedContentRejected, match='invalid saved input path'):
        ingest_saved_content(workspace, path)
    manifest['documents'][0].update(path='article.html', unknown_field='unexpected')
    persist(path, manifest)
    with pytest.raises(SavedContentRejected, match='Extra inputs'):
        ingest_saved_content(workspace, path)


def test_same_size_corrupted_archive_rejected_without_dangling_refs(inputs):
    workspace, path, _ = inputs
    first = ingest_saved_content(workspace, path)['items'][0]
    store = ArtifactStore(workspace)
    artifact = store.get_path(first['raw_hash'])
    before = artifact.read_bytes()
    artifact.write_bytes(b'x' * len(before))
    with pytest.raises(SavedContentRejected, match='corrupted'):
        ingest_saved_content(workspace, path)
    with db(workspace) as connection:
        assert connection.execute('SELECT COUNT(*) FROM source_snapshots').fetchone()[0] == 1
    assert artifact.read_bytes() == b'x' * len(before)  # no silent repair of retained corruption


def test_declared_html_media_case_and_parameters_bind_same_html_source(inputs):
    workspace, path, manifest = inputs
    manifest['documents'][0]['content_type'] = 'TEXT/HTML; charset=utf-8'
    persist(path, manifest)
    first = ingest_saved_content(workspace, path)['items'][0]
    assert first['body_hash'] is not None
    with db(workspace) as connection:
        assert connection.execute('SELECT source_type FROM sources').fetchone()[0] == 'html'
    manifest['documents'][0]['content_type'] = 'text/html'
    persist(path, manifest)
    reused = ingest_saved_content(workspace, path)['items'][0]
    assert reused['disposition'] == 'reused' and reused['snapshot_id'] == first['snapshot_id']


@pytest.mark.parametrize('body,archived', [('<body>XML core. Final XML caveat.</body>', True), ('<description>Only a summary</description>', False)])
def test_xml_article_body_and_description_boundary(inputs, body, archived):
    workspace, path, manifest = inputs
    raw = ('<article><title>XML article</title><published>2026-10-02</published>' + body + '</article>').encode()
    (path.parent / 'article.html').write_bytes(raw)
    manifest['documents'][0].update(content_type='application/xml', expected_raw_sha256=hashlib.sha256(raw).hexdigest())
    persist(path, manifest)
    item = ingest_saved_content(workspace, path)['items'][0]
    assert bool(item['body_hash']) is archived
    assert item['published_temporal']['normalized_value'] == '2026-10-02'
    assert item['fields']['title']['value'] == 'XML article'
    with db(workspace) as connection:
        assert connection.execute('SELECT source_type FROM sources').fetchone()[0] == 'xml'
    if archived:
        assert ArtifactStore(workspace).retrieve(item['body_hash']).decode().endswith('Final XML caveat.')
    else:
        assert not item['observation_ids']
