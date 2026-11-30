import os
os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///:memory:")
os.environ["UNIFIED_PLATFORM_ENABLED"]="true"
os.environ["AUTH_COOKIE_SECURE"]="false"
import sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"backend"))
import pytest, pytest_asyncio
from fastapi import FastAPI
from httpx import AsyncClient, ASGITransport
from sqlalchemy import select,text
if os.environ['DATABASE_URL'].startswith('postgresql'):
 import app.core.database as database
 from sqlalchemy.ext.asyncio import create_async_engine,async_sessionmaker
 from sqlalchemy.pool import NullPool
 database.engine=create_async_engine(os.environ['DATABASE_URL'],poolclass=NullPool)
 database.AsyncSessionLocal=async_sessionmaker(database.engine,expire_on_commit=False)
from app.core.database import engine, Base, AsyncSessionLocal
from app.core.platform_middleware import PlatformMiddleware
from app.core import platform_scope
from app.core.platform_policy import current_principal, Principal
from app.models.models import User,UserRole,Company,Greenhouse,Device,DeviceType,Image,Telemetry
from app.models.platform_access import PlatformAccess
from app.api import auth,platform,greenhouses,devices,photo_catalog
from datetime import datetime,timezone

class MemoryRedis:
 def __init__(self):self.values={}
 async def get(self,key):return self.values.get(key)
 async def set(self,key,value,**kw):self.values[key]=value
 async def expire(self,*args):return True
 async def delete(self,key):self.values.pop(key,None)

@pytest_asyncio.fixture
async def client(monkeypatch):
 current_principal.set(None)
 redis=MemoryRedis()
 async def get_redis():return redis
 monkeypatch.setattr(auth,"get_redis",get_redis)
 async with engine.begin() as con:
  await con.run_sync(Base.metadata.drop_all)
  await con.run_sync(Base.metadata.create_all)
 async with AsyncSessionLocal() as db:
  db.add_all([Company(id="ca",name="A"),Company(id="cb",name="B")])
  await db.flush()
  for uid,role,company in [("root",UserRole.SUPER_ADMIN,"ca"),("admin",UserRole.ADMIN,"ca"),("a",UserRole.VIEWER,"ca"),("a2",UserRole.VIEWER,"ca"),("b",UserRole.VIEWER,"cb")]:
   db.add(User(id=uid,username=uid,password_hash=auth._hash_password("Test-only-123"),role=role,company_id=company,is_active=True))
  await db.flush()
  for gid,cid in [("ga1","ca"),("ga2","ca"),("gb","cb")]:
   db.add(Greenhouse(id=gid,name=gid,company_id=cid,is_active=True))
   await db.flush()
   db.add(Device(id="d-"+gid,device_id="code-"+gid,name=gid,device_type=DeviceType.SENSOR,greenhouse_id=gid))
   await db.flush()
   db.add(Image(id="i-"+gid,device_id="d-"+gid,greenhouse_id=gid,storage_url="/uploads/"+gid+".jpg"))
   db.add(Telemetry(id="t-"+gid,device_id="d-"+gid,greenhouse_id=gid,company_id=cid,timestamp=datetime.now(timezone.utc),temperature=25.,humidity=60.))
  for uid,ids in [("a",["ga1"]),("a2",["ga2"]),("b",["gb"])]:
   db.add(PlatformAccess(user_id=uid,capabilities=["greenhouse.read","images.read","devices.read","ai.chat","ai.knowledge"],greenhouse_ids=ids,ai_role="employee",ai_domains=["种植管理"]))
  await db.commit()
 app=FastAPI();app.add_middleware(PlatformMiddleware)
 app.include_router(auth.router,prefix="/api/v1/auth")
 app.include_router(platform.router,prefix="/api/v1/platform")
 app.include_router(greenhouses.router,prefix="/api/v1/greenhouses")
 app.include_router(devices.router,prefix="/api/v1/devices")
 app.include_router(photo_catalog.router,prefix="/api/v1/photo-catalog")
 async with AsyncClient(transport=ASGITransport(app=app),base_url="http://testserver") as c:
  yield c
 current_principal.set(None)
 await engine.dispose()

async def token(c,user):
 r=await c.post("/api/v1/auth/login",json={"username":user,"password":"Test-only-123"})
 assert r.status_code==200,r.text
 return {"Authorization":"Bearer "+r.json()["token"]}

@pytest.mark.asyncio
async def test_one_login_cookie_and_identity(client):
 h=await token(client,"a")
 assert "HttpOnly" in client.cookies.jar._cookies["testserver.local"]["/"]["jy_platform_session"]._rest
 p=await client.get("/api/v1/platform/principal",headers=h)
 assert p.json()["id"]=="a" and p.json()["greenhouse_ids"]==["ga1"]
 assert (await client.get("/api/v1/platform/principal")).status_code==200

@pytest.mark.asyncio
@pytest.mark.parametrize("user,allowed,denied",[("a","ga1","ga2"),("a","ga1","gb"),("b","gb","ga1")])
async def test_company_and_individual_greenhouse_scope(client,user,allowed,denied):
 h=await token(client,user)
 items=(await client.get("/api/v1/greenhouses/",headers=h)).json()
 assert [x["id"] for x in items]==[allowed],items
 assert (await client.get("/api/v1/greenhouses/"+denied,headers=h)).status_code==404
 assert (await client.get("/api/v1/platform/greenhouses/"+denied+"/summary",headers=h)).status_code==404
 assert (await client.get("/api/v1/platform/greenhouses/"+allowed+"/summary",headers=h)).json()["readings"][0]["value"]==25.

@pytest.mark.asyncio
async def test_raw_sql_photo_ids_are_scoped():
 p=Principal("a","a","ca","viewer",frozenset(),("ga1",))
 stmt=platform_scope.scoped_sql(text("SELECT im.id FROM images im WHERE im.id=:id"),p)
 assert ":id" in str(stmt) and "ga1" in str(stmt) and "greenhouses" in str(stmt)
 with pytest.raises(Exception):platform_scope.scoped_sql(text("SELECT * FROM secrets"),p)

@pytest.mark.asyncio
async def test_admin_cannot_grant_cross_company_or_platform_privilege(client):
 h=await token(client,"admin")
 body={"capabilities":["greenhouse.read","ai.chat"],"greenhouse_ids":["gb"],"ai_domains":["种植管理"]}
 assert (await client.put("/api/v1/platform/users/a/access",headers=h,json=body)).status_code==403
 body["greenhouse_ids"]=["ga1"];body["capabilities"].append("system.manage")
 assert (await client.put("/api/v1/platform/users/a/access",headers=h,json=body)).status_code==403
 assert (await client.put("/api/v1/auth/users/b/toggle",headers=h)).status_code==404

@pytest.mark.asyncio
async def test_revoke_scope_and_module_without_relogin(client):
 user=await token(client,"a");admin=await token(client,"admin")
 body={"capabilities":["ai.chat"],"greenhouse_ids":[],"ai_domains":["种植管理"]}
 assert (await client.put("/api/v1/platform/users/a/access",headers=admin,json=body)).status_code==200
 assert (await client.get("/api/v1/greenhouses/",headers=user)).status_code==403
 assert (await client.get("/api/v1/platform/principal",headers=user)).json()["capabilities"]==["ai.chat"]

@pytest.mark.asyncio
async def test_logout_revokes_bearer_and_cookie(client):
 h=await token(client,"a")
 assert (await client.post("/api/v1/auth/logout",headers=h)).status_code==200
 assert (await client.get("/api/v1/platform/principal",headers=h)).status_code==401
 assert "jy_platform_session" not in client.cookies

@pytest.mark.asyncio
async def test_disable_rejects_existing_session(client):
 h=await token(client,"a");admin=await token(client,"admin")
 assert (await client.put("/api/v1/auth/users/a/toggle",headers=admin)).status_code==200
 assert (await client.get("/api/v1/platform/principal",headers=h)).status_code==401

@pytest.mark.asyncio
async def test_cookie_write_requires_csrf_header(client):
 await token(client,"admin")
 assert (await client.put("/api/v1/auth/users/a/toggle")).status_code==403

@pytest.mark.asyncio
async def test_execute_raw_sql_join_count_and_bind(client):
 p=Principal('a','a','ca','viewer',frozenset(),('ga1',))
 marker=current_principal.set(p)
 try:
  async with AsyncSessionLocal() as db:
   rows=(await db.execute(text('SELECT im.id FROM images im JOIN devices d ON d.id=im.device_id WHERE im.id != :excluded'),{'excluded':'nothing'})).all()
   assert rows==[('i-ga1',)]
   assert (await db.execute(text('SELECT COUNT(*) FROM telemetry'))).scalar()==1
   assert (await db.execute(select(Device))).scalars().one().id=='d-ga1'
 finally:current_principal.reset(marker)

@pytest.mark.asyncio
async def test_foreign_company_rebind_is_blocked(client):
 p=Principal('a','a','ca','viewer',frozenset(),('ga1',))
 marker=current_principal.set(p)
 try:
  async with AsyncSessionLocal() as db:
   device=(await db.execute(select(Device))).scalars().one()
   device.greenhouse_id='gb'
   with pytest.raises(Exception,match='未授权棚区'):
    await db.commit()
   await db.rollback()
 finally:current_principal.reset(marker)

@pytest.mark.asyncio
async def test_empty_scope_returns_no_rows(client):
 marker=current_principal.set(Principal('a','a','ca','viewer',frozenset(),()))
 try:
  async with AsyncSessionLocal() as db:
   assert (await db.execute(select(Telemetry))).scalars().all()==[]
   assert (await db.execute(text('SELECT COUNT(*) FROM images'))).scalar()==0
 finally:current_principal.reset(marker)

@pytest.mark.asyncio
async def test_business_codes_and_robot_ids_use_their_correct_namespace(client):
 from app.models.env_config import DeviceReportedConfig
 from app.models.models import NavPointDiscovery
 async with AsyncSessionLocal() as db:
  for gid in ['ga1','ga2','gb']:
   db.add(DeviceReportedConfig(device_id='code-'+gid,reported_version=1))
   db.add(NavPointDiscovery(id='nav-'+gid,robot_id='code-'+gid,nav_point_code='1',first_seen_at=datetime.now(timezone.utc),last_seen_at=datetime.now(timezone.utc)))
  await db.commit()
 marker=current_principal.set(Principal('a','a','ca','viewer',frozenset(),('ga1',)))
 try:
  async with AsyncSessionLocal() as db:
   assert (await db.execute(select(DeviceReportedConfig))).scalars().one().device_id=='code-ga1'
   assert (await db.execute(select(NavPointDiscovery))).scalars().one().robot_id=='code-ga1'
 finally:current_principal.reset(marker)

def test_command_writes_need_control_capability():
 from app.core.platform_policy import required_capability
 assert required_capability('/api/v1/devices/code-ga1/command','POST')=='operations.control'
 assert required_capability('/api/v1/env-config/devices','GET')=='devices.read'

@pytest.mark.asyncio
@pytest.mark.skipif(not os.environ['DATABASE_URL'].startswith('postgresql'),reason='PostgreSQL legacy photo SQL')
async def test_real_photo_catalog_union_and_cadence_are_scoped(client):
 async with engine.begin() as con:
  await con.execute(text('CREATE TABLE IF NOT EXISTS camera_photos (id varchar PRIMARY KEY, zone_id varchar, camera_id varchar, captured_at timestamptz, received_at timestamptz DEFAULT now(), captured_time_quality varchar, captured_time_source varchar, file_size bigint, original_filename varchar, filename_encoding varchar, mime varchar, thumbnail_path varchar)'))
  await con.execute(text('TRUNCATE camera_photos'))
  for gid in ['ga1','ga2','gb']:
   await con.execute(text('INSERT INTO camera_photos (id,camera_id,zone_id,mime) VALUES (:id,:cam,:gid,:mime)'),{'id':'cam-'+gid,'cam':'code-'+gid,'gid':gid,'mime':'image/jpeg'})
 h=await token(client,'a')
 result=await client.get('/api/v1/photo-catalog',headers=h)
 assert result.status_code==200,result.text
 assert {item['id'] for item in result.json()['items']}=={'i-ga1','cam-ga1'},result.text
 assert result.json()['total']==2
 assert (await client.get('/api/v1/photo-catalog?greenhouse_id=gb',headers=h)).json()['total']==0
 cadence=await client.get('/api/v1/photo-catalog/cadence',headers=h)
 assert cadence.status_code==200,cadence.text
