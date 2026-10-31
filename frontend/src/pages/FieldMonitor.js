import React, { useState, useEffect, useRef, useCallback } from 'react';
import { Card, Select, message, Button, Input } from 'antd';
import { ReloadOutlined, EnvironmentOutlined, WifiOutlined, DisconnectOutlined } from '@ant-design/icons';
import ReactECharts from 'echarts-for-react';
import api, { telemetryApi, authApi, createWebSocket } from '../services/api';

// 现场强光下高对比深色主题
const C = {
  bg:    '#0e1712',
  card:  '#16241d',
  text:  '#eef6f1',
  muted: '#84a89a',
  temp:  '#FF8A65',
  hum:   '#4FC3F7',
  co2:   '#CE93D8',
  soil:  '#81C784',
  border:'rgba(0,217,165,0.16)',
};

const fmtTime = (d) => {
  if (!d) return '--:--:--';
  const p = (n) => String(n).padStart(2, '0');
  return `${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
};

function BigMetric({ label, value, unit, color }) {
  return (
    <div style={{ flex: 1, background: C.card, borderRadius: 14, padding: '18px 14px', border: `1px solid ${C.border}`, textAlign: 'center' }}>
      <div style={{ fontSize: 13, color: C.muted, marginBottom: 8 }}>{label}</div>
      <div style={{ fontSize: 58, fontWeight: 800, lineHeight: 1, color }}>
        {value != null ? value : '—'}
        <span style={{ fontSize: 20, fontWeight: 500, marginLeft: 4, color: C.muted }}>{unit}</span>
      </div>
    </div>
  );
}

function SmallMetric({ label, value, unit, color }) {
  return (
    <div style={{ background: C.card, borderRadius: 10, padding: '10px 12px', border: `1px solid ${C.border}` }}>
      <div style={{ fontSize: 11, color: C.muted }}>{label}</div>
      <div style={{ fontSize: 20, fontWeight: 700, color }}>
        {value != null ? `${value}${unit}` : '—'}
      </div>
    </div>
  );
}

export default function FieldMonitor() {
  const [token, setToken] = useState(() => localStorage.getItem('token'));
  const [devices, setDevices] = useState([]);
  const [deviceId, setDeviceId] = useState(null);
  const [latest, setLatest] = useState(null);
  const [history, setHistory] = useState([]);
  const [lastUpdate, setLastUpdate] = useState(null);
  const [creds, setCreds] = useState({ username: '', password: '' });
  const [loginErr, setLoginErr] = useState('');

  const deviceIdRef = useRef(null);
  deviceIdRef.current = deviceId;

  const loadDevices = useCallback(async () => {
    try {
      const r = await api.get('/devices?device_type=sensor');
      const list = Array.isArray(r.data) ? r.data : [];
      setDevices(list);
      if (!deviceIdRef.current && list.length) {
        const online = list.find((d) => d.is_online) || list[0];
        setDeviceId(online.device_id);
      }
    } catch (e) { console.log('loadDevices err', e); }
  }, []);

  const loadLatest = useCallback(async () => {
    const id = deviceIdRef.current;
    if (!id) return;
    try {
      const r = await telemetryApi.latest(id);
      const d = r.data && typeof r.data === 'object' && Object.keys(r.data).length ? r.data : null;
      setLatest(d);
      setLastUpdate(new Date());
    } catch (e) {
      if (e.response && e.response.status !== 404) console.log('latest err', e);
    }
  }, []);

  const loadHistory = useCallback(async () => {
    const id = deviceIdRef.current;
    if (!id) return;
    try {
      const r = await telemetryApi.list({ device_id: id, hours: 6, limit: 120 });
      setHistory(Array.isArray(r.data) ? [...r.data].reverse() : []);
    } catch (e) { console.log('history err', e); }
  }, []);

  const doLogin = async () => {
    setLoginErr('');
    if (!creds.username || !creds.password) { setLoginErr('请输入账号和密码'); return; }
    try {
      const r = await authApi.login(creds);
      const t = r.data?.token || r.data?.access_token;
      if (!t) throw new Error('no token');
      localStorage.setItem('token', t);
      setToken(t);
      message.success('登录成功');
    } catch (e) {
      setLoginErr('登录失败，请检查账号密码');
    }
  };

  useEffect(() => { if (token) loadDevices(); }, [token, loadDevices]);

  useEffect(() => {
    if (!deviceId) return;
    loadLatest();
    loadHistory();
    const t = setInterval(loadLatest, 3000);
    return () => clearInterval(t);
  }, [deviceId, loadLatest, loadHistory]);

  // WS 实时推送：收到任意帧即重新拉当前设备最新值（不依赖其 payload 内容）
  useEffect(() => {
    if (!token) return;
    let ws;
    try { ws = createWebSocket(() => loadLatest()); } catch (e) { /* ignore */ }
    return () => { if (ws && ws.close) ws.close(); };
  }, [token, loadLatest]);

  // ── 未登录：内联极简登录卡（专页自包含）──────────────────
  if (!token) {
    return (
      <div style={{ minHeight: '100vh', background: C.bg, display: 'flex', alignItems: 'center', justifyContent: 'center', padding: 16 }}>
        <div style={{ width: '100%', maxWidth: 360, background: C.card, borderRadius: 16, padding: 24, border: `1px solid ${C.border}` }}>
          <div style={{ fontSize: 20, fontWeight: 800, color: C.text, marginBottom: 4 }}>现场监测</div>
          <div style={{ fontSize: 12, color: C.muted, marginBottom: 20 }}>登录后查看大棚温湿度</div>
          <div style={{ marginBottom: 12 }}>
            <div style={{ fontSize: 12, color: C.muted, marginBottom: 6 }}>账号</div>
            <Input value={creds.username} onChange={(e) => setCreds({ ...creds, username: e.target.value })} placeholder="用户名" onPressEnter={doLogin} />
          </div>
          <div style={{ marginBottom: 16 }}>
            <div style={{ fontSize: 12, color: C.muted, marginBottom: 6 }}>密码</div>
            <Input.Password value={creds.password} onChange={(e) => setCreds({ ...creds, password: e.target.value })} placeholder="密码" onPressEnter={doLogin} />
          </div>
          {loginErr && <div style={{ color: '#ff7875', fontSize: 12, marginBottom: 10 }}>{loginErr}</div>}
          <Button type="primary" block onClick={doLogin}>登录</Button>
          <div style={{ fontSize: 11, color: C.muted, marginTop: 14, textAlign: 'center' }}>测试环境默认 admin / admin123456</div>
        </div>
      </div>
    );
  }

  const device = devices.find((d) => d.device_id === deviceId);
  const online = device?.is_online;
  const temp = latest?.temperature;
  const hum = latest?.humidity;

  const trendOption = {
    backgroundColor: 'transparent',
    grid: { left: 36, right: 10, top: 26, bottom: 24 },
    tooltip: { trigger: 'axis', backgroundColor: 'rgba(20,30,24,0.95)', borderColor: C.border, textStyle: { color: C.text, fontSize: 11 } },
    legend: { data: ['温度', '湿度'], top: 0, textStyle: { color: C.muted, fontSize: 11 } },
    xAxis: {
      type: 'category',
      data: history.map((t) => fmtTime(new Date(t.timestamp))),
      axisLabel: { color: C.muted, fontSize: 9, hideOverlap: true },
      axisLine: { lineStyle: { color: 'rgba(255,255,255,0.08)' } },
    },
    yAxis: [
      { type: 'value', axisLabel: { color: C.muted, fontSize: 9 }, splitLine: { lineStyle: { color: 'rgba(255,255,255,0.05)' } } },
      { type: 'value', axisLabel: { color: C.muted, fontSize: 9 }, splitLine: { show: false } },
    ],
    series: [
      { name: '温度', type: 'line', smooth: true, symbol: 'none', connectNulls: false, data: history.map((t) => (t.temperature != null ? Number(t.temperature).toFixed(1) : null)), itemStyle: { color: C.temp }, lineStyle: { width: 2 } },
      { name: '湿度', type: 'line', smooth: true, symbol: 'none', connectNulls: false, yAxisIndex: 1, data: history.map((t) => (t.humidity != null ? Number(t.humidity).toFixed(1) : null)), itemStyle: { color: C.hum }, lineStyle: { width: 2 } },
    ],
  };

  return (
    <div style={{ minHeight: '100vh', background: C.bg, color: C.text, padding: 14, maxWidth: 520, margin: '0 auto' }}>
      {/* 顶部栏 */}
      <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', marginBottom: 12 }}>
        <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
          <EnvironmentOutlined style={{ color: C.soil, fontSize: 18 }} />
          <span style={{ fontSize: 17, fontWeight: 800 }}>现场监测</span>
        </div>
        <div style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
          <span style={{ fontSize: 11, color: C.muted }}>{fmtTime(lastUpdate)}</span>
          <Button type="text" icon={<ReloadOutlined style={{ color: C.muted }} />} onClick={() => { loadLatest(); loadHistory(); }} />
        </div>
      </div>

      {/* 设备选择 */}
      <Select
        value={deviceId}
        onChange={setDeviceId}
        style={{ width: '100%', marginBottom: 14 }}
        placeholder="选择监测设备"
        options={devices.map((d) => ({ value: d.device_id, label: `${d.name}${d.is_online ? '  🟢' : '  ⚪'}` }))}
      />

      {/* 在线状态 */}
      <div style={{ display: 'flex', alignItems: 'center', gap: 6, marginBottom: 14, fontSize: 12 }}>
        {online ? <WifiOutlined style={{ color: C.soil }} /> : <DisconnectOutlined style={{ color: '#ff7875' }} />}
        <span style={{ color: online ? C.muted : '#ff7875' }}>
          {online ? `设备在线 · ${device?.name || deviceId}` : `设备离线或暂无数据 · ${device?.name || deviceId}`}
        </span>
      </div>

      {/* 温湿度大卡 */}
      <div style={{ display: 'flex', gap: 12, marginBottom: 14 }}>
        <BigMetric label="温度" value={temp != null ? Number(temp).toFixed(1) : null} unit="°C" color={C.temp} />
        <BigMetric label="湿度" value={hum != null ? Number(hum).toFixed(0) : null} unit="%" color={C.hum} />
      </div>

      {/* 次级指标 */}
      <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: 10, marginBottom: 14 }}>
        <SmallMetric label="CO₂" value={latest?.co2_level != null ? Number(latest.co2_level).toFixed(0) : null} unit=" ppm" color={C.co2} />
        <SmallMetric label="土壤湿度" value={latest?.soil_moisture != null ? Number(latest.soil_moisture).toFixed(0) : null} unit=" %" color={C.soil} />
        <SmallMetric label="土壤温度" value={latest?.soil_temperature != null ? Number(latest.soil_temperature).toFixed(1) : null} unit=" °C" color={C.temp} />
        <SmallMetric label="光照强度" value={latest?.light_intensity != null ? Number(latest.light_intensity).toFixed(0) : null} unit=" lux" color="#F5E663" />
      </div>

      {/* 趋势 */}
      <div style={{ background: C.card, borderRadius: 14, padding: '12px 8px 4px', border: `1px solid ${C.border}` }}>
        <div style={{ fontSize: 12, color: C.muted, padding: '0 6px 6px' }}>近 6 小时趋势</div>
        {history.length > 0
          ? <ReactECharts option={trendOption} style={{ height: 180 }} />
          : <div style={{ height: 180, display: 'flex', alignItems: 'center', justifyContent: 'center', color: C.muted, fontSize: 12 }}>暂无历史数据</div>}
      </div>

      <div style={{ textAlign: 'center', color: C.muted, fontSize: 11, marginTop: 16 }}>
        数据每 3 秒自动刷新 · 浏览器“添加到主屏幕”即可当 App 使用
      </div>
    </div>
  );
}
