"""Disposable host for the released Work and Workspace owners behind the released service."""
import json
import os
import sys
import uuid
from pathlib import Path

import psycopg
import uvicorn
from psycopg.rows import dict_row
from sprintctl import pg, pg_migrations
from sprintctl.vuoro_adapter import register_work_catalog
from sprintctl.work_application import WorkApplication
from vuoro_service.app import ServiceSettings, create_app
from vuoro_service.catalog import CatalogRegistry
from vuoro_service.identity import Identity, StaticBearerIdentityResolver
from vuoro_workspace import FsObjectStore, migrate_schema
from vuoro_workspace.vuoro_adapter import KnowledgeApplication, register_knowledge_catalog

root = Path(sys.argv[1]); config = json.loads((root/'config.json').read_text())
connect = lambda: psycopg.connect(config['work_dsn'], row_factory=dict_row)
store = pg.PgStore(conn=connect(), repo_id=config['repo_id'], authority_repo_uuid=str(uuid.uuid4()), connection_factory=connect)
pg.init_db(store)
store.remote_schema_version = pg_migrations.CURRENT_SCHEMA_VERSION
sprint = pg.create_sprint(store, 'Disposable delivery', 'one bounded task', '2026-01-01', '2026-12-31', 'active')
track = pg.get_or_create_track(store, sprint, 'delivery')
item = pg.create_work_item(store, sprint, track, 'Sanitize canonical ancestry observations', description=config['goal'])
frozen = pg.reserve(store, item, actor='disposable-operator', session_id=uuid.uuid4().hex, role='execution',
                    acceptance_contract={'evidence_obligations':['tests', 'review']})
pg.release_reservation(store, frozen['id'])

schema, role = 'knowledge_e2e', 'knowledge_e2e_rt'
admin = psycopg.connect(config['workspace_dsn'], autocommit=True)
migrate_schema(admin, schema)
admin.execute(f'CREATE ROLE {role} NOLOGIN')
admin.execute(f'GRANT USAGE ON SCHEMA {schema} TO {role}')
admin.execute(f'GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA {schema} TO {role}')
def knowledge_connection():
    connection = psycopg.connect(config['workspace_dsn'], autocommit=True)
    connection.execute(f'SET ROLE {role}')
    return connection

registry = CatalogRegistry()
register_work_catalog(registry, WorkApplication.postgres(store))
register_knowledge_catalog(registry, KnowledgeApplication(knowledge_connection, FsObjectStore(root/'objects'),
                                                          schema=schema, runtime_role=role))
identities = {row['token']:Identity(name, config['environment'], frozenset(row['authorities']),
                                    repo_ids=frozenset({config['repo_id']}), workspace_id='disposable-workspace',
                                    principal_id=row['principal_id'], client_id=row.get('client_id'), grant_id=row.get('grant_id'))
              for name, row in config['identities'].items()}
app = create_app(settings=ServiceSettings(environment_name=config['environment'], environment_class='development',
                                          compatibility_state='compatible'),
                 registry=registry, identity_resolver=StaticBearerIdentityResolver(identities))
(root/'work.json').write_text(json.dumps({'item_id':item, 'release_digest':frozen['release_digest']}))
uvicorn.run(app, host='127.0.0.1', port=config['ports']['work'], ssl_certfile=config['cert'], ssl_keyfile=config['key'],
            log_level='warning')
