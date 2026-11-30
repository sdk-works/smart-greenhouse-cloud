import LoginPage from './pages/LoginPage';
import AIWorkspace from './pages/AIWorkspace';
import AccountAccess from './pages/AccountAccess';
import {PlatformContext} from './services/PlatformContext';
import {canOpen,firstAllowedPath} from './services/platformAccess.mjs';
import api from './services/api';
import React, { useState, useEffect, useRef } from 'react';
import { BrowserRouter, Routes, Route, Link, useLocation, Navigate } from 'react-router-dom';
import { Button, Badge, Avatar, Space, Typography, Dropdown, ConfigProvider, Tooltip, message, Drawer, Tabs, Result, Spin } from 'antd';
import {
  DashboardOutlined, DatabaseOutlined, AppstoreOutlined,
  PictureOutlined, SettingOutlined, BellOutlined,
  UserOutlined, HomeOutlined, EnvironmentOutlined,
  DeploymentUnitOutlined, TeamOutlined, LogoutOutlined, MenuOutlined,
  RobotOutlined,
} from '@ant-design/icons';

import LandingPage      from './pages/LandingPage';
import Dashboard        from './pages/Dashboard';
import GreenhouseWorkbench from './pages/GreenhouseWorkbench';
import DeviceManagement from './pages/DeviceManagement';
import DataCenter       from './pages/DataCenter';
import ImageGallery     from './pages/ImageGallery';
import SystemSettings   from './pages/SystemSettings';
import DeploymentPage   from './pages/DeploymentPage';
import UserManage       from './pages/UserManage';
import RobotControl     from './pages/RobotControl';
import FieldMonitor      from './pages/FieldMonitor';
// 旧点位入口统一转到大棚工作台，旧组件源文件保留。
import InspectionBatchesPage from './pages/InspectionBatchesPage';
import { workspaceLink, safeReturnPath } from './services/workspaceLinks.mjs';
import { createWebSocket, authApi, userApi } from './services/api';

const { Text } = Typography;

const NAV = [
  { key:'/ai/chat', icon:<RobotOutlined />, label:'AI 对话' },
  { key:'/ai/documents', icon:<DatabaseOutlined />, label:'知识资料' },
  { key:'/ai/images', icon:<PictureOutlined />, label:'AI 图像工具' },
  { key:'/ai/reviews', icon:<TeamOutlined />, label:'专家审核' },
  { key:'/ai/team', icon:<TeamOutlined />, label:'团队问答' },
  { key:'/ai/settings', icon:<SettingOutlined />, label:'模型配置' },
  { key:'/dashboard',   icon:<DashboardOutlined />,       label:'园区总览'  },
  { key:'/greenhouses', icon:<EnvironmentOutlined />,    label:'大棚'  },
  { key:'/devices',     icon:<AppstoreOutlined />,       label:'设备台账' },
  { key:'/robot-control', icon:<RobotOutlined />,        label:'远程控制'  },
  { key:'/field-monitor', icon:<EnvironmentOutlined />,  label:'现场监测'  },
  { key:'/deployments', icon:<DeploymentUnitOutlined />,label:'巡检任务'  },
  { key:'/inspection-batches', icon:<DeploymentUnitOutlined />,label:'巡检批次'  },
  { key:'/data',        icon:<DatabaseOutlined />,       label:'数据中心'  },
  { key:'/images',      icon:<PictureOutlined />,        label:'图像管理'  },
  { key:'/users',       icon:<TeamOutlined />,           label:'用户管理'  },
  { key:'/settings',    icon:<SettingOutlined />,        label:'系统配置'  },
];

const C = { teal:'#00D9A5', tealDk:'#00A87A', border:'rgba(0,217,165,0.18)', muted:'#8aab9e', text:'#1a4a38' };

const NAV_SECTIONS = [
  {label:'AI 与知识',keys:['/ai/chat','/ai/documents','/ai/images','/ai/reviews','/ai/team','/ai/settings']},
  {label:'日常管理',keys:['/dashboard','/greenhouses','/field-monitor','/images']},
  {label:'现场作业',keys:['/deployments','/inspection-batches','/robot-control']},
  {label:'更多与管理',keys:['/data','/devices','/users','/settings']},
];
const NAV_ROLES = {
  '/deployments':['super_admin','admin','operator'],
  '/inspection-batches':['super_admin','admin','operator'],
  '/robot-control':['super_admin','admin'],
  '/devices':['super_admin','admin'],
  '/users':['super_admin','admin'],
  '/settings':['super_admin'],
};
function Navigation({role,principal,collapsed=false,onSelect=()=>{}}) {
  const location=useLocation();
  return NAV_SECTIONS.map(section=>{
    const items=section.keys.map(key=>NAV.find(n=>n.key===key)).filter(n=>canOpen(principal,n.key));
    if(!items.length)return null;
    return <section key={section.label} aria-label={section.label}>
      {!collapsed&&<div style={{padding:'16px 12px 7px',fontSize:11,color:C.muted}}>{section.label}</div>}
      {items.map(item=><Link key={item.key} to={item.key} title={item.label} onClick={onSelect} style={{textDecoration:'none'}}><div style={{display:'flex',alignItems:'center',gap:12,padding:'12px',borderRadius:10,marginBottom:4,background:location.pathname.startsWith(item.key)?'rgba(0,217,165,0.12)':'transparent',color:C.text,fontSize:14}}>{item.icon}{!collapsed&&<span>{item.label}</span>}</div></Link>)}
    </section>;
  });
}

function WorkspaceSwitch() {
  return <span style={{fontSize:13,fontWeight:700,color:C.tealDk}}>京阳智农</span>;
}
function AccessBoundary({principal,children}) {
  const location=useLocation();
  if(location.pathname==='/no-access') return <Result status="403" title="账号尚未获准使用任何功能" subTitle="请联系管理员配置功能与棚区范围。"/>;
  if(!canOpen(principal,location.pathname)) return <Result status="403" title="当前账号无此功能权限"
    extra={<Link to={firstAllowedPath(principal)}><Button type="primary">打开已授权功能</Button></Link>}/>;
  return children;
}
function UnifiedAccounts(){return <Tabs destroyInactiveTabPane items={[
  {key:'access',label:'功能与数据范围',children:<AccountAccess/>},
  {key:'accounts',label:'账号与平台角色',children:<UserManage/>},
]}/>;}

// ── 侧边栏 ───────────────────────────────────────────────
function Sider({ collapsed, onCollapse, role, principal }) {
  return (
    <div style={{ width:collapsed?58:196, minHeight:'100vh', background:'rgba(255,255,255,0.82)', backdropFilter:'blur(20px)', borderRight:'1px solid '+C.border, display:'flex', flexDirection:'column', transition:'width 0.2s', position:'fixed', left:0, top:0, bottom:0, zIndex:100, boxShadow:'0 4px 12px rgba(0,100,70,0.06)' }}>
      <div onClick={onCollapse} style={{ height:60, display:'flex', alignItems:'center', padding:collapsed?'0 15px':'0 18px', borderBottom:'1px solid '+C.border, cursor:'pointer', gap:12 }}>
        <div style={{ width:28, height:28, borderRadius:8, background:'linear-gradient(135deg,'+C.teal+','+C.tealDk+')', display:'flex', alignItems:'center', justifyContent:'center', fontSize:16, color:'#fff', flexShrink:0 }}>🌿</div>
        {!collapsed && <div style={{ fontSize:15, fontWeight:700, color:C.text }}>京阳智农 · 温室与 AI</div>}
      </div>

      <div style={{ flex:1, padding:'8px 6px', overflowY:'auto' }}>
        <Navigation role={role} principal={principal} collapsed={collapsed}/>
      </div>
    </div>
  );
}

// ── 顶部栏 ───────────────────────────────────────────────
function TopBar({ alerts, onClearAlerts, wsStatus, mobile, onMenu, principal }) {
  const location = useLocation();
  const title = NAV.find(n => location.pathname.startsWith(n.key))?.label || '控制台';

  const handleLogout = async () => {
    try { await authApi.logout(); } catch { message.error("退出失败，请重试"); return; }
    localStorage.removeItem('token');
    message.success('已退出登录');
    window.location.href = '/login';
  };

  const userMenu = {
    items: [
      { key:'logout', icon:<LogoutOutlined />, label:'退出登录', onClick:handleLogout }
    ]
  };

  return (
    <div style={{ height:60, background:'rgba(255,255,255,0.9)', backdropFilter:'blur(12px)', borderBottom:'1px solid '+C.border, display:'flex', alignItems:'center', justifyContent:'space-between', padding:'0 20px', boxShadow:'0 2px 8px rgba(0,0,0,0.04)' }}>
      <div style={{display:'flex',alignItems:'center',gap:10}}>
        {mobile && <MenuOutlined onClick={onMenu} style={{fontSize:21,color:C.text,cursor:'pointer'}} />}
        <WorkspaceSwitch /><div style={{ fontSize:16, fontWeight:600, color:C.text }}>{title}</div>
      </div>
      <div style={{ display:'flex', alignItems:'center', gap:16 }}>
        {!mobile && <div style={{ display:'flex', alignItems:'center', gap:6, fontSize:12, color: wsStatus==='connected'?C.tealDk:(wsStatus==='unauthorized'||wsStatus==='forbidden'?'#c0392b':'#999') }}>
          <div style={{ width:6, height:6, borderRadius:'50%', background:wsStatus==='connected'?C.teal:(wsStatus==='unauthorized'||wsStatus==='forbidden'?'#c0392b':'#ccc') }} />
          {wsStatus==='connected' ? '实时通道已连接' : (wsStatus==='unauthorized' ? '实时通道未登录' : wsStatus==='forbidden' ? '实时通道无权限' : '实时通道连接中...')}
        </div>}

        {!mobile && <Link to="/landing" style={{ display:'flex', alignItems:'center', gap:4, color:C.tealDk, textDecoration:'none', fontSize:12 }}>
          <HomeOutlined /> 返回首页大屏
        </Link>}

        <div style={{ position:'relative' }}>
          <BellOutlined style={{ fontSize:19, color:'#666' }} />
        </div>

        <Dropdown menu={userMenu}>
          <div style={{ display:'flex', alignItems:'center', gap:8, cursor:'pointer' }}>
            <div style={{ width:32, height:32, borderRadius:'50%', background:'linear-gradient(135deg,'+C.teal+','+C.tealDk+')' }}>👤</div>
            <div>
              <div style={{ fontSize:13, fontWeight:600 }}>{principal?.username}</div>
              <div style={{ fontSize:11, color:'#888' }}>在线</div>
            </div>
          </div>
        </Dropdown>
      </div>
    </div>
  );
}

// ── 登录校验 ───────────────────────────────────────────────
function RequireAuth({ children }) {
  const location = useLocation();
  const token = localStorage.getItem('token');
  if (!token) {
    return <Navigate to={`/login?returnTo=${encodeURIComponent(safeReturnPath(location.pathname + location.search))}`} replace />;
  }
  return children;
}

function VersionWatcher() {
  const [baseline, setBaseline] = useState(null);
  const [nextVersion, setNextVersion] = useState(null);
  useEffect(() => {
    let active = true;
    const check = async () => {
      try {
        const response = await fetch(`/version.json?t=${Date.now()}`, { cache:'no-store' });
        if (!response.ok) return;
        const data = await response.json();
        if (!active || !data.version) return;
        if (!baseline) setBaseline(data.version);
        else if (data.version !== baseline) setNextVersion(data.version);
      } catch (_) {}
    };
    check(); const timer = setInterval(check, 60000);
    return () => { active = false; clearInterval(timer); };
  }, [baseline]);
  if (!nextVersion) return null;
  return <button onClick={() => window.location.reload()} style={{position:'fixed',zIndex:9999,left:'50%',top:12,transform:'translateX(-50%)',border:0,borderRadius:22,padding:'10px 18px',background:'#00A87A',color:'#fff',fontWeight:700,boxShadow:'0 6px 24px rgba(0,80,55,.28)',cursor:'pointer'}}>发现新版本，点击刷新</button>;
}

// ── 主布局 ───────────────────────────────────────────────
function MainLayout() {
  const [principal,setPrincipal]=useState(null);
  const role=principal?.role;
  useEffect(()=>{
    let active=true;
    const load=()=>api.get('/platform/principal').then(r=>{if(active)setPrincipal(r.data);}).catch(()=>{});
    const expired=()=>{localStorage.removeItem('token');window.location.replace('/login');};
    load();const timer=setInterval(load,15000);
    window.addEventListener('platform-session-expired',expired);
    return()=>{active=false;clearInterval(timer);window.removeEventListener('platform-session-expired',expired);};
  },[]);
  const [collapsed, setCollapsed] = useState(false);
  const [mobile, setMobile] = useState(() => window.innerWidth < 768);
  const [mobileOpen, setMobileOpen] = useState(false);
  const [alerts, setAlerts] = useState([]);
  const [wsStatus, setWsStatus] = useState('connecting');
  const wsRef = useRef(null);

  useEffect(() => {
    wsRef.current = createWebSocket(msg => {
      if (msg.type === 'alert') setAlerts(prev => [...prev, msg].slice(-8));
    }, setWsStatus);
    return () => wsRef.current?.close();
  }, []);
  useEffect(() => {
    const update = () => setMobile(window.innerWidth < 768);
    window.addEventListener('resize', update);
    return () => window.removeEventListener('resize', update);
  }, []);

  return (
    <RequireAuth>
      <PlatformContext.Provider value={principal}>
      {!principal?<Spin tip="正在核对账号权限"/>:<div style={{ display:'flex', minHeight:'100vh' }}>
        {!mobile && <Sider role={role} principal={principal} collapsed={collapsed} onCollapse={() => setCollapsed(!collapsed)} />}
        <Drawer title="京阳智农 · 温室与 AI" placement="left" width={280} open={mobileOpen} onClose={()=>setMobileOpen(false)} styles={{body:{padding:10}}}>
          <Navigation role={role} principal={principal} onSelect={()=>setMobileOpen(false)}/>
          <Link to="/landing" onClick={()=>setMobileOpen(false)} style={{display:'flex',alignItems:'center',gap:12,padding:'14px 12px',fontSize:16,color:C.tealDk,textDecoration:'none'}}><HomeOutlined />返回首页大屏</Link>
        </Drawer>
        <div style={{ 
          flex:1, 
          minWidth:0,
          marginLeft:mobile?0:(collapsed?58:196), 
          display:'flex', 
          flexDirection:'column',
          minHeight: '100vh'
        }}>
          <TopBar principal={principal} alerts={alerts} onClearAlerts={() => setAlerts([])} wsStatus={wsStatus} mobile={mobile} onMenu={()=>setMobileOpen(true)} />
          <div style={{ flex:1, padding:mobile?8:16, overflow:'auto', minWidth:0 }}>
            <AccessBoundary principal={principal}><Routes>
              <Route path="/ai/:page" element={<AIWorkspace/>}/>
              <Route path="/no-access" element={null}/>
              <Route path="/landing" element={<LandingPage/>}/>
              <Route path="/dashboard" element={<Dashboard />} />
              <Route path="/greenhouses" element={<GreenhouseWorkbench />} />
              <Route path="/greenhouses/:greenhouseId" element={<GreenhouseWorkbench />} />
              <Route path="/devices" element={<DeviceManagement />} />
              <Route path="/robot-control" element={<RobotControl />} />
              <Route path="/field-monitor" element={<FieldMonitor />} />
              <Route path="/deployments" element={<DeploymentPage />} />
              <Route path="/inspection-batches" element={<InspectionBatchesPage />} />
              <Route path="/point-config" element={<Navigate to="/greenhouses" replace />} />
              <Route path="/data" element={<DataCenter />} />
              <Route path="/images" element={<ImageGallery />} />
              <Route path="/users" element={<UnifiedAccounts />} />
              <Route path="/settings" element={<SystemSettings />} />
              <Route path="*" element={<Navigate to={firstAllowedPath(principal)} replace />} />
            </Routes></AccessBoundary>
          </div>
        </div>
      </div>}
      </PlatformContext.Provider>
    </RequireAuth>
  );
}

// ── 入口 ───────────────────────────────────────────────
export default function App() {
  return (
    <ConfigProvider theme={{token:{colorPrimary:'#00D9A5',colorSuccess:'#00D9A5',borderRadius:8}}}>
      <VersionWatcher />
      <BrowserRouter>
        <Routes>
          <Route path="/" element={<Navigate to="/login" replace />} />
          <Route path="/login" element={<LoginPage />} />
          <Route path="/*" element={<MainLayout />} />
        </Routes>
      </BrowserRouter>
    </ConfigProvider>
  );
}
