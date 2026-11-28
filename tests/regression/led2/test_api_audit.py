import asyncio,json,sys,uuid
from pathlib import Path
from unittest.mock import AsyncMock
sys.path.insert(0,str(Path(__file__).resolve().parents[3]/'backend'))
from fastapi import FastAPI,Depends
from httpx import AsyncClient,ASGITransport
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine,async_sessionmaker
from app.core.config import settings
from app.core.database import get_db
from app.models.models import Base,User,UserRole,Greenhouse,Device
from app.api import devices,dtu_v2,device_health
from app.api.auth import get_current_user
from app.mqtt.mqtt_service import mqtt_service
async def main():
 import os
 test_url=os.environ.get('ENVMON_TEST_DATABASE_URL')
 if not test_url:raise RuntimeError('Set ENVMON_TEST_DATABASE_URL to a dedicated PostgreSQL test database')
 url=make_url(test_url);assert url.database and 'test' in url.database.lower()
 schema='audit_'+uuid.uuid4().hex[:12]
 boot=create_async_engine(url)
 async with boot.begin() as c:await c.execute(text('CREATE SCHEMA '+schema))
 eng=create_async_engine(url,connect_args={'server_settings':{'search_path':schema}})
 async with eng.begin() as c:await c.run_sync(Base.metadata.create_all)
 factory=async_sessionmaker(eng,expire_on_commit=False)
 async with factory() as db:
  for code,name in [('a','A greenhouse'),('b','B greenhouse')]:db.add(Greenhouse(id='gh-'+code,name=name,company_id=None))
  await db.commit()
  # Company FK target tables are not needed for isolation predicates; set distinct IDs in transaction after disabling FK only in test schema is unnecessary: use existing model Company.
  from app.models.models import Company
  a=Company(id='company-a',name='A');b=Company(id='company-b',name='B');db.add_all([a,b]);await db.flush()
  for code in ['a','b']:
   gh=await db.get(Greenhouse,'gh-'+code);gh.company_id='company-'+code
   db.add(Device(id='dev-'+code,device_id='AUDIT-'+code,name='Device '+code,device_type='sensor',greenhouse_id=gh.id))
  await db.execute(text("CREATE TABLE dtu_v2_binding(dtu_id varchar(64) PRIMARY KEY,uid varchar(24),device_id varchar(100) UNIQUE,assignment_version integer DEFAULT 0,state varchar(20),last_nonce varchar(32),operator varchar(100),created_at timestamptz DEFAULT now(),updated_at timestamptz DEFAULT now())"))
  await db.execute(text("INSERT INTO dtu_v2_binding(dtu_id,uid,device_id,state,assignment_version,last_nonce) VALUES('DTU-B','000000000000000000000001','AUDIT-b','REGISTERED',1,'1234567890ABCDEF')"))
  await db.commit()
 user=User(id='viewer-a',username='viewer-a',role=UserRole.VIEWER,company_id='company-a',is_active=True)
 async def auth():return user
 async def session():
  async with factory() as db:yield db
 class Cache:
  async def get(self,key):return None
 devices.get_redis=AsyncMock(return_value=Cache())
 device_health._emqx_clients=AsyncMock(return_value={})
 app=FastAPI();app.dependency_overrides[get_current_user]=auth;app.dependency_overrides[get_db]=session
 for route,prefix in [(devices.router,'/devices'),(dtu_v2.router,'/dtu-v2'),(device_health.router,'/health')]:app.include_router(route,prefix=prefix,dependencies=[Depends(get_current_user)])
 results=[]
 async with AsyncClient(transport=ASGITransport(app=app),base_url='http://isolated.test') as c:
  r=await c.get('/devices/');ids=[x['device_id'] for x in r.json()];results.append(dict(test='company_A_device_list',http=r.status_code,pass_=ids==['AUDIT-a']))
  r=await c.get('/devices/dev-b');results.append(dict(test='company_A_reads_company_B_device',http=r.status_code,pass_=r.status_code in [403,404]))
  r=await c.get('/dtu-v2/pending');leaked=any(x['device_code']=='AUDIT-b' for x in r.json().get('items',[]));results.append(dict(test='company_A_reads_company_B_identity_queue',http=r.status_code,pass_=not leaked))
  r=await c.get('/health/AUDIT-b/health');results.append(dict(test='company_A_reads_company_B_health',http=r.status_code,pass_=r.status_code in [403,404]))
  r=await c.post('/devices/dev-b/command',json={'command':'test'});results.append(dict(test='viewer_command_denied',http=r.status_code,pass_=r.status_code==403))
  r=await c.delete('/devices/dev-b');results.append(dict(test='viewer_delete_denied',http=r.status_code,pass_=r.status_code==403))
 mqtt_service.publish_dtu_v2_config=AsyncMock(return_value=True)
 admin=User(username='testadmin',role=UserRole.SUPER_ADMIN)
 async with factory() as db:
  await db.execute(text("INSERT INTO dtu_v2_binding(dtu_id,uid,state,last_nonce) VALUES('NEW-DTU','000000000000000000000001','DISCOVERED','1234567890ABCDEF')"));await db.commit()
  body=dtu_v2.AssignRequest(device_code='JY099',greenhouse_id='gh-a')
  a=await dtu_v2.assign('NEW-DTU',body,db,admin);b=await dtu_v2.assign('NEW-DTU',body,db,admin)
  results.append(dict(test='identical_pending_approval_is_idempotent',versions=[a['assignment_version'],b['assignment_version']],pass_=a['assignment_version']==b['assignment_version']))
 # Exercise actual device ingest without broker/cache side effects.
 import app.mqtt.mqtt_service as ingest
 from app.models.models import Telemetry
 ingest.AsyncSessionLocal=factory
 svc=ingest.MQTTService();svc._publish_device_ack=AsyncMock();svc._push_realtime=AsyncMock()
 async with factory() as db:
  await db.execute(text("CREATE TABLE device_receipts(device_id varchar(100),msg_id varchar(200),digest varchar(64),kind varchar(30),created_at timestamptz DEFAULT now(),PRIMARY KEY(device_id,msg_id))"));await db.commit()
 packet=dict(type='telemetry',schema_version=1,device_id='AUDIT-a',msg_id='AUDIT-a/9/1',boot_id=9,seq=1,time_quality=0,data={'temperature':25.6,'humidity':68.2,'valid':[1]*8})
 assert await svc._handle_device_telemetry('AUDIT-a',packet)
 assert await svc._handle_device_telemetry('AUDIT-a',packet)
 async with factory() as db:
  n=(await db.execute(text("SELECT count(*) FROM telemetry WHERE msg_id='AUDIT-a/9/1'"))).scalar()
 results.append(dict(test='duplicate_telemetry_one_row_and_reack',rows=n,ack_count=svc._publish_device_ack.await_count,pass_=n==1 and svc._publish_device_ack.await_count==2))
 conflict={**packet,'data':{**packet['data'],'temperature':99.0}}
 before=svc._publish_device_ack.await_count;accepted=await svc._handle_device_telemetry('AUDIT-a',conflict)
 results.append(dict(test='same_id_different_content_rejected_without_stored_ack',pass_=not accepted and svc._publish_device_ack.await_count==before))
 concurrent={**packet,'msg_id':'AUDIT-a/9/2','seq':2}
 accepted=await asyncio.gather(*[svc._handle_device_telemetry('AUDIT-a',concurrent) for _ in range(8)])
 async with factory() as db:n=(await db.execute(text("SELECT count(*) FROM telemetry WHERE msg_id='AUDIT-a/9/2'"))).scalar()
 results.append(dict(test='eight_concurrent_duplicates_one_row',rows=n,pass_=all(accepted) and n==1))
 invalid={**packet,'msg_id':'AUDIT-a/9/3','seq':3,'data':{**packet['data'],'valid':[0]*8}}
 assert await svc._handle_device_telemetry('AUDIT-a',invalid)
 async with factory() as db:value=(await db.execute(text("SELECT temperature FROM telemetry WHERE msg_id='AUDIT-a/9/3'"))).scalar()
 results.append(dict(test='invalid_channel_not_persisted_as_valid_numeric',persisted_temperature=value,pass_=value is None))
 from types import SimpleNamespace
 frame=dict(type='env_health',device_id='AUDIT-a',identity_ready=True,boot_id=9)
 wire=json.dumps(frame)+'\n'
 decoder=ingest.MQTTService();decoder._dispatch_payload_one=AsyncMock()
 await decoder._dispatch_payload(SimpleNamespace(topic='agri/device/AUDIT-a/up',payload=wire.encode()))
 results.append(dict(test='complete_mqtt_json_dispatched',pass_=decoder._dispatch_payload_one.await_count==1))
 decoder._dispatch_payload_one.reset_mock()
 await decoder._dispatch_payload(SimpleNamespace(topic='agri/device/AUDIT-a/up',payload=(wire+wire).encode()))
 results.append(dict(test='two_newline_json_objects_dispatched',pass_=decoder._dispatch_payload_one.await_count==2))
 decoder._dispatch_payload_one.reset_mock();cut=len(wire)//2
 for fragment in [wire[:cut],wire[cut:]]:await decoder._dispatch_payload(SimpleNamespace(topic='agri/device/AUDIT-a/up',payload=fragment.encode()))
 results.append(dict(test='one_json_split_across_mqtt_messages_reassembled',dispatched=decoder._dispatch_payload_one.await_count,pass_=decoder._dispatch_payload_one.await_count==1))
 # Cross-company writes must be denied even to tenant administrators.
 user.role=UserRole.ADMIN
 async with AsyncClient(transport=ASGITransport(app=app),base_url='http://isolated.test') as c:
  for method,path,body in [('put','/devices/dev-b',{'name':'unauthorized'}),('post','/devices/dev-b/command',{'command':'test'}),('post','/devices/',{'device_id':'AUDIT-cross','name':'cross','device_type':'sensor','greenhouse_id':'gh-b'}),('put','/devices/dev-a',{'greenhouse_id':'gh-b'})]:
   response=await getattr(c,method)(path,json=body)
   results.append(dict(test='tenant_admin_cross_company_'+method+'_'+path,http=response.status_code,pass_=response.status_code in [403,404]))
  r=await c.get('/devices/dev-b/logs');results.append(dict(test='cross_company_logs_denied',http=r.status_code,pass_=r.status_code==404))
  r=await c.get('/devices/dev-b/status');results.append(dict(test='cross_company_cache_denied',http=r.status_code,pass_=r.status_code==404))
  r=await c.get('/devices/dev-b/mqtt-topics');results.append(dict(test='cross_company_topics_denied',http=r.status_code,pass_=r.status_code==404))
  r=await c.get('/health/health');items=r.json()['items'];results.append(dict(test='health_list_company_scope',pass_=all(x['device_id']!='AUDIT-b' for x in items)))
  r=await c.put('/dtu-v2/DTU-B/asset',json={'uid':'000000000000000000000001','dtu_sn':'TEST_DTU_000001'});results.append(dict(test='tenant_admin_cannot_change_physical_asset',http=r.status_code,pass_=r.status_code==403))
 async with factory() as db:
  asset=await dtu_v2.set_asset('NEW-DTU',dtu_v2.AssetRequest(uid='000000000000000000000001',dtu_sn='TEST_DTU_000001'),db,admin)
  conf=(await db.execute(text("SELECT config FROM devices WHERE device_id='JY099'"))).scalar()
  results.append(dict(test='platform_asset_binding_persisted',pass_=conf.get('dtu_sn')=='TEST_DTU_000001' and asset['device_code']=='JY099'))
 from app.core.company_scope import can_access_company,DEFAULT_COMPANY_ID
 results.append(dict(test='null_company_records_not_visible_to_other_company',pass_=not can_access_company(user,None)))
 default_user=User(role=UserRole.VIEWER,company_id=DEFAULT_COMPANY_ID)
 results.append(dict(test='legacy_null_company_visible_to_default_company',pass_=can_access_company(default_user,None)))
 from app.mqtt.device_framing import DeviceJsonFrames
 f=DeviceJsonFrames(max_bytes=128,max_topics=2,ttl=5)
 first=b'{"type":"x","word":"';tail='温度"}\n'.encode()
 assert f.feed('a',first,now=0)==[]
 results.append(dict(test='split_utf8_preserved',pass_=f.feed('a',tail[:2],now=1)==[] and f.feed('a',tail[2:],now=2)[0]['word']=='温度'))
 f.feed('a',b'{"partial":',now=3);res=f.feed('a',b'{"new":1}\n',now=9)
 results.append(dict(test='expired_partial_does_not_poison_next_message',pass_=res==[{'new':1}]))
 f.feed('a',b'x'*200,now=10);res=f.feed('a',b'suffix\n{"valid":1}\n',now=11)
 results.append(dict(test='oversized_frame_discard_and_recover',pass_=res==[{'valid':1}]))
 for k in ['a','b','c']:f.feed(k,b'{"partial":',now=12)
 results.append(dict(test='framer_topic_memory_bounded',pass_=len(f.buffers)<=2))
 report={'schema':schema,'results':results,'scope':'Production route functions on isolated PostgreSQL schema; no real MQTT publishes or production database writes'}
 Path(__file__).with_name('api-audit-results.json').write_text(json.dumps(report,indent=2))
 print(json.dumps(report,indent=2))
 await eng.dispose();await boot.dispose()
asyncio.run(main())
