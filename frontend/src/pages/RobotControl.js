/**
 * RobotControl.js — 小车远程手动控制（契约 jy.robot.teleop/1.0，C3）
 *
 * 安全约束（每一条都对应契约条款，不要"优化"掉）：
 *  1. 按住才动：pointerdown 起 10Hz 运动帧，松开即停 —— 没有"点一下就持续走"的模式
 *  2. 松手 / 滑出 / 失焦 / 切后台 / 页面隐藏 / WS 断开，全部走同一个 hardStop()
 *  3. 断链或反馈过期（300ms 无帧 / 车端 feedback_age_ms>300）→ 方向键置灰且自动停车
 *  4. 停止按钮独立可用：不依赖 WS 与 gate（有会话就能点），WS 不通时自动降级走 HTTP
 *  5. 挑战过期不下发：300ms 内没拿到新 challenge 就停，不发"赌一把"的指令
 */
import React, { useCallback, useEffect, useRef, useState } from 'react';
import { Alert, Button, Card, Col, Empty, Row, Select, Space, Tag, Typography, message } from 'antd';
import {
  ArrowDownOutlined, ArrowLeftOutlined, ArrowRightOutlined, ArrowUpOutlined,
  PauseCircleOutlined, PoweroffOutlined, ReloadOutlined, RobotOutlined,
} from '@ant-design/icons';
import { deviceApi, teleopApi, TELEOP } from '../services/api';

const { Text, Title } = Typography;

const C = {
  teal: '#00D9A5', tealDk: '#00A87A', border: 'rgba(0,217,165,0.18)',
  muted: '#8aab9e', text: '#1a4a38', danger: '#e5484d',
};

// RFC4122 v4 UUID。注意：生产站是 http://（非安全上下文），window.crypto.randomUUID
// 在此环境下为 undefined，原 fallback 会退化成 `Date.now()-hex` 的非法值，被车端按契约
// 拒收（BAD_MESSAGE）并污染 deny_reasons。这里手动实现 v4，保证任何环境都产出合法 UUID。
const uuid = () => {
  const rand = (window.crypto && window.crypto.getRandomValues)
    ? window.crypto.getRandomValues(new Uint8Array(16))
    : Array.from({ length: 16 }, () => (Math.random() * 256) | 0);
  rand[6] = (rand[6] & 0x0f) | 0x40;   // version 4
  rand[8] = (rand[8] & 0x3f) | 0x80;   // variant 10xx
  const h = (n) => rand[n].toString(16).padStart(2, '0');
  return `${h(0)}${h(1)}${h(2)}${h(3)}-${h(4)}${h(5)}-${h(6)}${h(7)}-${h(8)}${h(9)}-${h(10)}${h(11)}${h(12)}${h(13)}${h(14)}${h(15)}`;
};

// API 基址可能是 `/api/v1` 或绝对地址，WS 需要同源推导
function wsBase() {
  const raw = process.env.REACT_APP_API_URL || '/api/v1';
  if (/^https?:\/\//.test(raw)) return raw.replace(/^http/, 'ws');
  const proto = window.location.protocol === 'https:' ? 'wss' : 'ws';
  return `${proto}://${window.location.host}${raw}`;
}

// 文案按车端 2026-10-31 实测结果写：left/right 只有 wz，vx=0，
// 单独按住就是原地自转（四轮对角反号 ±49.9°）。写成"左转/右转"会让用户
// 以为车往左前方开，实际原地转圈——这个体感落差必须在按钮上就说清。
const DIRS = [
  { action: 'forward', label: '前进', icon: <ArrowUpOutlined />, col: 2, row: 1 },
  { action: 'left', label: '原地左转', icon: <ArrowLeftOutlined />, col: 1, row: 2 },
  { action: 'right', label: '原地右转', icon: <ArrowRightOutlined />, col: 3, row: 2 },
  { action: 'reverse', label: '后退', icon: <ArrowDownOutlined />, col: 2, row: 3 },
];

// 键盘映射：WASD 与方向键等价；空格 = 急停。契约 V1 只支持 4 个单值方向，
// 所以摇杆/键盘都只能量化到这 4 个，不支持斜向"边走边转"。
const KEYMAP = {
  ArrowUp: 'forward', w: 'forward', W: 'forward',
  ArrowDown: 'reverse', s: 'reverse', S: 'reverse',
  ArrowLeft: 'left', a: 'left', A: 'left',
  ArrowRight: 'right', d: 'right', D: 'right',
};

// 拖动圆盘：松手回中、越界夹紧、死区不动作，输出 4 个量化方向之一
function JoystickPad({ disabled, activeAction, onDir }) {
  const ref = useRef(null);
  const [knob, setKnob] = useState({ x: 0, y: 0 });
  const [drag, setDrag] = useState(false);
  const SIZE = 240, R = 100, KNOB = 30, DEAD = 24, CX = SIZE / 2;

  const resolve = (dx, dy) => {
    if (Math.hypot(dx, dy) < DEAD) return null;
    if (Math.abs(dx) < Math.abs(dy)) return dy < 0 ? 'forward' : 'reverse';
    return dx < 0 ? 'left' : 'right';
  };
  const move = (e) => {
    const rect = ref.current.getBoundingClientRect();
    let dx = e.clientX - (rect.left + CX);
    let dy = e.clientY - (rect.top + CX);
    const dist = Math.hypot(dx, dy);
    if (dist > R - KNOB) { const s = (R - KNOB) / dist; dx *= s; dy *= s; }
    setKnob({ x: dx, y: dy });
    onDir(resolve(dx, dy));
  };
  const down = (e) => {
    if (disabled) return;
    e.currentTarget.setPointerCapture?.(e.pointerId);
    setDrag(true);
    move(e);
  };
  const up = () => {
    if (!drag) return;
    setDrag(false);
    setKnob({ x: 0, y: 0 });
    onDir(null);
  };

  const sectors = [
    { a: 'forward', x: CX, y: 24, label: '↑' },
    { a: 'reverse', x: CX, y: SIZE - 24, label: '↓' },
    { a: 'left', x: 24, y: CX, label: '↺' },
    { a: 'right', x: SIZE - 24, y: CX, label: '↻' },
  ];

  return (
    <div
      ref={ref}
      onPointerDown={down}
      onPointerMove={drag ? move : undefined}
      onPointerUp={up}
      onPointerCancel={up}
      style={{
        position: 'relative', width: SIZE, height: SIZE, margin: '0 auto',
        borderRadius: '50%', background: '#eafaf4',
        border: `2px solid ${disabled ? '#cfe9df' : C.border}`,
        touchAction: 'none', userSelect: 'none',
        cursor: disabled ? 'not-allowed' : 'grab',
      }}
    >
      <div style={{ position: 'absolute', left: CX, top: CX, width: DEAD * 2, height: DEAD * 2, borderRadius: '50%', transform: 'translate(-50%,-50%)', border: '1px dashed #bcd7cd' }} />
      {sectors.map(s => (
        <div key={s.a} style={{ position: 'absolute', left: s.x, top: s.y, transform: 'translate(-50%,-50%)', color: activeAction === s.a ? C.tealDk : C.muted, fontWeight: 700, fontSize: 20 }}>
          {s.label}
        </div>
      ))}
      <div style={{ position: 'absolute', left: CX + knob.x, top: CX + knob.y, width: KNOB * 2, height: KNOB * 2, borderRadius: '50%', transform: 'translate(-50%,-50%)', background: activeAction ? C.teal : '#bfe9d8', boxShadow: '0 2px 8px rgba(0,0,0,0.18)', transition: drag ? 'none' : 'all 120ms' }} />
    </div>
  );
}

export default function RobotControl() {
  const [robots, setRobots] = useState([]);
  const [robotId, setRobotId] = useState(null);
  const [status, setStatus] = useState(null);       // GET status（2s 轮询）
  const [session, setSession] = useState(null);     // 后端 session 对象
  const [wsState, setWsState] = useState('idle');   // idle|connecting|open|closed|denied
  const [holding, setHolding] = useState(null);
  const [busy, setBusy] = useState(false);
  const [logs, setLogs] = useState([]);
  const [, setTick] = useState(0);                  // 200ms 重算 gate

  const wsRef = useRef(null);
  const sessionRef = useRef(null);
  const challengeRef = useRef(null);                // {challenge_id, expires_robot_ms, receivedAt}
  const lastFrameAtRef = useRef(0);
  const seqRef = useRef(0);
  const holdTimerRef = useRef(null);
  const holdActionRef = useRef(null);
  const renewTimerRef = useRef(null);
  const statusRef = useRef(null);
  const reconnectTimerRef = useRef(null);
  const closingRef = useRef(false);                 // 主动释放中，不做自动重连

  const log = useCallback((text, level = 'info') => {
    setLogs(prev => [{ t: new Date().toLocaleTimeString('zh-CN', { hour12: false }), text, level },
      ...prev].slice(0, 12));
  }, []);

  // ── 机器人列表 ────────────────────────────────────────────
  // 已绑定大棚的 robot 走常规列表；未绑定的只在 unbound=true 下可见（需 manage_robots 权限），
  // 所以查两次取并集——只查一次会出现"明明登记了却选不到车"。
  useEffect(() => {
    const load = async () => {
      const merge = (arr, list) => {
        const seen = new Set(arr.map(r => r.device_id));
        return arr.concat((list || []).filter(r => !seen.has(r.device_id)));
      };
      let list = [];
      try {
        const r1 = await deviceApi.list({ device_type: 'robot' });
        list = merge(list, r1.data);
      } catch { /* 权限或网络问题先忽略，下面还有 unbound 兜底 */ }
      try {
        const r2 = await deviceApi.list({ device_type: 'robot', unbound: true });
        list = merge(list, r2.data);
      } catch { /* 无 manage_robots 权限时正常 403，忽略 */ }

      setRobots(list);
      if (list.length && !robotId) setRobotId(list[0].device_id);
      if (!list.length) log('未登记任何 ROBOT 类型设备，请先在设备管理里添加', 'warn');
    };
    load();
  }, []);  // 只加载一次

  // ── 状态轮询（2s，仅作展示；实时判定走 WS 帧）────────────
  useEffect(() => {
    if (!robotId) return undefined;
    let alive = true;
    const pull = async () => {
      try {
        const { data } = await teleopApi.status(robotId);
        if (!alive) return;
        setStatus(data);
        statusRef.current = data;
      } catch { /* 轮询失败不打扰用户，置灰逻辑由 WS 帧兜底 */ }
    };
    pull();
    const timer = setInterval(pull, 2000);
    return () => { alive = false; clearInterval(timer); };
  }, [robotId]);

  // ── 200ms 重算 gate（反馈过期要"看见就置灰"，不能等 2s）──
  useEffect(() => {
    const timer = setInterval(() => setTick(t => t + 1), 200);
    return () => clearInterval(timer);
  }, []);

  const wsOpen = () => wsRef.current && wsRef.current.readyState === WebSocket.OPEN;
  const frameFresh = () => Date.now() - lastFrameAtRef.current <= 500;
  const challengeFresh = () => {
    const ch = challengeRef.current;
    return !!ch && Date.now() - ch.receivedAt <= TELEOP.CHALLENGE_VALID_MS;
  };
  const vehicleLive = () =>
    statusRef.current?.connection_state === 'LIVE'
    && Number(statusRef.current?.feedback_age_ms ?? 9999) <= TELEOP.FEEDBACK_STALE_MS;

  const canMove = () => wsOpen() && frameFresh() && challengeFresh() && vehicleLive();

  // ── 帧发送 ────────────────────────────────────────────────
  const sendMotion = (action) => {
    const s = sessionRef.current;
    const ch = challengeRef.current;
    if (!wsOpen() || !s || !ch) return false;
    if (Date.now() - ch.receivedAt > TELEOP.CHALLENGE_VALID_MS) return false;  // 挑战过期不发
    seqRef.current += 1;
    try {
      wsRef.current.send(JSON.stringify({
        schema: TELEOP.SCHEMA, type: 'motion', robot_id: robotId,
        boot_id: s.boot_id, session_id: s.session_id, lease_id: s.lease_id,
        command_id: uuid(), seq: seqRef.current, action, deadman: true,
        profile_id: TELEOP.PROFILE, mapping_hash: s.mapping_hash,
        challenge_id: ch.challenge_id, expires_robot_ms: ch.expires_robot_ms,
      }));
      return true;
    } catch {
      return false;
    }
  };

  const sendStopFrame = (reason = 'client_release') => {
    const s = sessionRef.current;
    if (!wsOpen() || !s) return false;
    seqRef.current += 1;
    try {
      wsRef.current.send(JSON.stringify({
        schema: TELEOP.SCHEMA, type: 'stop', robot_id: robotId,
        boot_id: s.boot_id, session_id: s.session_id, lease_id: s.lease_id,
        command_id: uuid(), seq: seqRef.current, reason,
      }));
      return true;
    } catch {
      return false;
    }
  };

  const clearHold = () => {
    if (holdTimerRef.current) { clearInterval(holdTimerRef.current); holdTimerRef.current = null; }
    holdActionRef.current = null;
    setHolding(null);
  };

  // 唯一的停止入口：所有"松手/滑出/失焦/切后台/断链/反馈过期"都走这里
  const hardStop = useCallback((reason, opts = {}) => {
    const wasHolding = !!holdActionRef.current;
    clearHold();
    const s = sessionRef.current;
    if (!s) return;
    // 没在动就不补发停止帧，免得给车端塞无意义的 stop（真正的急停走 force）
    if (!wasHolding && !opts.force) return;
    const sent = sendStopFrame(reason);
    if (!sent && opts.httpFallback) {
      // WS 不通：降级 HTTP，保证"停止"这条路径永远有人接
      teleopApi.stop(robotId, s.session_id, {
        schema: TELEOP.SCHEMA, request_id: uuid(), reason,
      }).catch(() => log('HTTP 停止也失败，请立即到车旁断开电源', 'error'));
    }
    if (wasHolding) log(`已停止（${reason}）`, 'warn');
  }, [robotId, log]);

  // ── 按住才动 ──────────────────────────────────────────────
  const startHold = (action, opts = {}) => {
    if (holdActionRef.current) {
      // 契约 V1 的 action 是单值枚举，车端引擎也只有一个 vx/wz 出口。
      // 静默吞掉会让用户以为按钮坏了，必须说明"同时按无效"。
      if (!opts.silent) message.info('一次只能按一个方向，请先松开再按另一个');
      return;
    }
    if (!canMove()) { if (!opts.silent) message.warning('当前不可控制，请检查连接与反馈'); return; }
    holdActionRef.current = action;
    setHolding(action);
    if (!sendMotion(action)) {
      hardStop('send_failed');
      message.error('指令下发失败，已自动停止');
      return;
    }
    holdTimerRef.current = setInterval(() => {
      if (!canMove()) { hardStop('feedback_stale', { httpFallback: true }); return; }
      if (!sendMotion(holdActionRef.current)) hardStop('send_failed', { httpFallback: true });
    }, TELEOP.MOTION_INTERVAL_MS);
  };

  const endHold = (reason) => {
    if (!holdActionRef.current) return;
    hardStop(reason);
  };

  // 摇杆 / 键盘统一入口：action=null 即停；切换方向时直接改 action 并补发一帧，
  // 不重发 stop（车端每帧取最新 action，切换是连续的），10Hz 循环继续。
  const applyDirection = (action) => {
    if (action === holdActionRef.current) return;
    if (!action) { endHold('release'); return; }
    if (!holdActionRef.current) {
      startHold(action, { silent: true });
    } else {
      holdActionRef.current = action;
      setHolding(action);
      if (!sendMotion(action)) hardStop('send_failed', { httpFallback: true });
    }
  };

  // 全局监听器只在挂载时注册一次，直接引用 endHold 会锁住首次渲染的闭包
  // （那时 robotId 还是 null，发出去的停止帧 robot_id=null 会被车端判 BAD_MESSAGE）。
  // 用 ref 每次渲染刷新，监听器始终调到最新的处理函数。
  const endHoldRef = useRef(null);
  const stopFrameRef = useRef(null);
  endHoldRef.current = endHold;
  stopFrameRef.current = sendStopFrame;

  // ── 全局兜底：失焦 / 切后台 / 页面隐藏 ────────────────────
  useEffect(() => {
    const onBlur = () => endHoldRef.current?.('window_blur');
    const onVisibility = () => { if (document.hidden) endHoldRef.current?.('page_hidden'); };
    const onUnload = () => { if (holdActionRef.current) stopFrameRef.current?.('page_unload'); };
    window.addEventListener('blur', onBlur);
    document.addEventListener('visibilitychange', onVisibility);
    window.addEventListener('beforeunload', onUnload);
    return () => {
      window.removeEventListener('blur', onBlur);
      document.removeEventListener('visibilitychange', onVisibility);
      window.removeEventListener('beforeunload', onUnload);
    };
  }, []);

  // 按住期间一旦 gate 失效（断链/反馈过期），立刻停
  useEffect(() => {
    if (holdActionRef.current && !canMove()) hardStop('gate_lost', { httpFallback: true });
  });

  // ── WS ────────────────────────────────────────────────────
  const closeWs = () => {
    if (reconnectTimerRef.current) { clearTimeout(reconnectTimerRef.current); reconnectTimerRef.current = null; }
    if (wsRef.current) {
      wsRef.current.onclose = null;
      try { wsRef.current.close(1000); } catch { /* ignore */ }
      wsRef.current = null;
    }
  };

  const connectWs = useCallback(async (s) => {
    setWsState('connecting');
    const { data } = await teleopApi.ticket(robotId, s.session_id);
    const url = `${wsBase()}/robots/${robotId}/teleop/operator-ws`;
    const ws = new WebSocket(url);
    wsRef.current = ws;

    ws.onopen = () => {
      ws.send(JSON.stringify({ schema: TELEOP.SCHEMA, type: 'auth', ticket: data.ticket }));
    };
    ws.onmessage = (ev) => {
      lastFrameAtRef.current = Date.now();
      let msg;
      try { msg = JSON.parse(ev.data); } catch { return; }
      if (msg.type === 'challenge') {
        // 原样保存，绝不自己"续期"——expires 是车端时钟
        challengeRef.current = {
          challenge_id: msg.challenge_id,
          expires_robot_ms: msg.expires_robot_ms,
          receivedAt: Date.now(),
        };
      } else if (msg.type === 'state') {
        setStatus(prev => ({ ...(prev || {}), ...msg }));
        statusRef.current = { ...(statusRef.current || {}), ...msg };
      } else if (msg.type === 'command_ack') {
        if (msg.phase === 'REJECTED') log(`车端拒绝：${msg.code}`, 'error');
        if (msg.phase === 'STOP_CONFIRMED') log('车端确认停车', 'ok');
      } else if (msg.type === 'lease_revoked') {
        log(`租约被撤销：${msg.reason || '-'}`, 'warn');
        hardStop('lease_revoked');
        setSession(null); sessionRef.current = null;
      }
    };
    ws.onclose = (e) => {
      const denied = e.code === 4401 || e.code === 4403;
      setWsState(denied ? 'denied' : 'closed');
      challengeRef.current = null;
      hardStop(denied ? 'ws_denied' : 'ws_closed', { httpFallback: true });
      if (denied) { log(`WS 被拒绝(${e.code})，请刷新页面或重新申请控制`, 'error'); return; }
      if (!closingRef.current && sessionRef.current) {
        log('WS 断开，3 秒后重连', 'warn');
        reconnectTimerRef.current = setTimeout(() => {
          if (sessionRef.current && !closingRef.current) {
            connectWs(sessionRef.current).catch(() => setWsState('closed'));
          }
        }, 3000);
      }
    };
    ws.onerror = () => { /* onclose 统一处理 */ };
    log('已连接车端通道', 'ok');
    setWsState('open');
  }, [robotId, log, hardStop]);

  // ── 会话 ──────────────────────────────────────────────────
  const acquire = async () => {
    if (!robotId) return;
    setBusy(true);
    closingRef.current = false;
    try {
      const st = statusRef.current || (await teleopApi.status(robotId)).data;
      if (st.connection_state !== 'LIVE') { message.error('车端不在线，无法申请控制'); return; }
      const body = {
        schema: TELEOP.SCHEMA, request_id: uuid(), profile_id: TELEOP.PROFILE,
        protocol_hash: TELEOP.PROTOCOL_HASH, mapping_hash: st.mapping_hash || undefined,
        expected_boot_id: st.boot_id || undefined,
      };
      const { data } = await teleopApi.create(robotId, body);
      let s = data.session;
      setSession(s); sessionRef.current = s;
      log(`会话 ${s.state}`, 'info');

      // 等车端 lease_ready
      for (let i = 0; i < 30 && s.state === 'REQUESTED'; i += 1) {
        await new Promise(r => setTimeout(r, 100));
        const r2 = await teleopApi.session(robotId, s.session_id);
        s = r2.data.session;
        setSession(s); sessionRef.current = s;
      }
      if (s.state !== 'READY' && s.state !== 'ACTIVE') {
        message.error(`会话未就绪：${s.state}`);
        log(`会话未就绪：${s.state}`, 'error');
        return;
      }
      await connectWs(s);
    } catch (e) {
      const d = e?.response?.data?.detail;
      const code = typeof d === 'object' ? d?.code : d;
      message.error(code ? `申请失败：${code}` : '申请控制失败');
      log(`申请失败：${code || e?.message}`, 'error');
    } finally {
      setBusy(false);
    }
  };

  const release = async (reason = 'operator_release') => {
    const s = sessionRef.current;
    if (!s) return;
    closingRef.current = true;
    setBusy(true);
    try {
      clearHold();
      sendStopFrame('release');
      closeWs();
      await teleopApi.release(robotId, s.session_id, {
        schema: TELEOP.SCHEMA, request_id: uuid(), reason,
      });
      log('已释放控制', 'ok');
    } catch {
      log('释放失败（会话可能已失效）', 'error');
    } finally {
      setSession(null); sessionRef.current = null;
      setWsState('idle');
      setBusy(false);
    }
  };

  // 租约续期：1s 一次
  useEffect(() => {
    if (!session || !['READY', 'ACTIVE'].includes(session.state)) return undefined;
    renewTimerRef.current = setInterval(async () => {
      const s = sessionRef.current;
      if (!s) return;
      try {
        const { data } = await teleopApi.renew(robotId, s.session_id, {
          schema: TELEOP.SCHEMA, request_id: uuid(),
        });
        setSession(data.session); sessionRef.current = data.session;
      } catch (e) {
        const d = e?.response?.data?.detail;
        const code = typeof d === 'object' ? d?.code : d;
        log(`续期失败：${code || '-'}`, 'error');
        hardStop('lease_renew_failed', { httpFallback: true });
        // 控制权已经没了就别再每秒撞一次：停掉续期、清本地会话、关通道
        if (code === 'SESSION_REVOKED' || code === 'FORBIDDEN' || code === 'LEASE_EXPIRED') {
          clearInterval(renewTimerRef.current);
          setSession(null); sessionRef.current = null;
          closeWs(); setWsState('idle');
          message.warning(`控制权已失效（${code}），请重新申请`);
        }
      }
    }, TELEOP.LEASE_RENEW_MS);
    return () => clearInterval(renewTimerRef.current);
  }, [session?.session_id, session?.state, robotId, log, hardStop]);

  // 换车/离开页面：先释放，别把控制权挂在那儿
  useEffect(() => {
    const onLeave = () => { if (sessionRef.current) { stopFrameRef.current?.('page_leave'); } };
    window.addEventListener('pagehide', onLeave);
    return () => {
      window.removeEventListener('pagehide', onLeave);
      clearHold();
      clearInterval(renewTimerRef.current);
      closeWs();
    };
  }, []);

  const stopNow = () => {
    hardStop('operator_stop_button', { httpFallback: true, force: true });
    message.info('已下发停止');
  };

  // ── 键盘控制：WASD / 方向键 = 4 方向，空格 = 急停（须在 stopNow 之后，避免 TDZ）──
  useEffect(() => {
    const list = [];
    const typing = (t) => t && (t.tagName === 'INPUT' || t.tagName === 'SELECT'
      || t.tagName === 'TEXTAREA' || t.isContentEditable);
    const onKey = (e) => {
      if (typing(e.target)) return;
      if (e.key === ' ') { e.preventDefault(); stopNow(); return; }
      const action = KEYMAP[e.key];
      if (!action) return;
      e.preventDefault();               // 避免方向键滚动页面
      if (!list.includes(action)) list.push(action);
      applyDirection(list[list.length - 1]);   // 后按的键优先
    };
    const onKeyUp = (e) => {
      const action = KEYMAP[e.key];
      if (!action) return;
      for (let i = list.length - 1; i >= 0; i -= 1) if (list[i] === action) list.splice(i, 1);
      applyDirection(list.length ? list[list.length - 1] : null);
    };
    const clearKeys = () => { list.length = 0; };
    window.addEventListener('keydown', onKey);
    window.addEventListener('keyup', onKeyUp);
    window.addEventListener('blur', clearKeys);   // 失焦清空，防"卡键"
    return () => {
      window.removeEventListener('keydown', onKey);
      window.removeEventListener('keyup', onKeyUp);
      window.removeEventListener('blur', clearKeys);
    };
  }, [applyDirection, stopNow]);

  // ── 展示 ──────────────────────────────────────────────────
  const gate = canMove();
  const hasSession = !!session && ['READY', 'ACTIVE'].includes(session.state);
  const connState = status?.connection_state || 'OFFLINE';
  const leaseLeft = session?.display_expires_at
    ? Math.max(0, Math.round((new Date(session.display_expires_at) - Date.now()) / 1000))
    : null;

  const gateHint = !hasSession ? '未取得控制权'
    : wsState !== 'open' ? '控制通道未连接'
      : !frameFresh() ? '车端反馈中断'
        : !challengeFresh() ? '挑战已过期（等车端心跳）'
          : !vehicleLive() ? '车端反馈迟滞'
            : '';

  return (
    <div style={{ padding: 24, background: '#f6fbf9', minHeight: '100vh' }}>
      <Row justify="space-between" align="middle" style={{ marginBottom: 16 }}>
        <Space align="center" size={12}>
          <RobotOutlined style={{ fontSize: 22, color: C.tealDk }} />
          <Title level={4} style={{ margin: 0, color: C.text }}>远程手动控制</Title>
          <Tag color={connState === 'LIVE' ? 'green' : connState === 'STALE' ? 'orange' : 'red'}>
            {connState === 'LIVE' ? '车端在线' : connState === 'STALE' ? '反馈迟滞' : '车端离线'}
          </Tag>
          {gateHint && <Tag color="default">{gateHint}</Tag>}
        </Space>
        <Space>
          <Select
            style={{ width: 220 }}
            placeholder="选择小车"
            value={robotId}
            onChange={v => { if (sessionRef.current) release('switch_robot'); setRobotId(v); }}
            options={robots.map(r => ({ value: r.device_id, label: `${r.name}（${r.device_id}）` }))}
          />
          <Button icon={<ReloadOutlined />} onClick={() => teleopApi.status(robotId)
            .then(r => { setStatus(r.data); statusRef.current = r.data; })}>刷新</Button>
        </Space>
      </Row>

      {!robots.length && (
        <Card variant="outlined" style={{ borderColor: C.border }}>
          <Empty description="没有 ROBOT 类型设备。先到「设备管理」登记小车（device_type=robot），再用 scripts/teleop/seed_robot.py 写入设备令牌。" />
        </Card>
      )}

      {!!robots.length && (
        <Row gutter={16}>
          <Col xs={24} lg={14}>
            <Card variant="outlined" style={{ borderColor: C.border, marginBottom: 16 }}
              title="控制盘" extra={
                hasSession
                  ? <Tag color="processing">租约剩余 {leaseLeft ?? '-'}s</Tag>
                  : <Tag>未取得控制</Tag>
              }>
              <JoystickPad disabled={!gate} activeAction={holding} onDir={applyDirection} />
              <div style={{ textAlign: 'center', color: C.muted, fontSize: 12, margin: '10px 0 2px' }}>
                鼠标按住圆盘拖动，或键盘 {' '}
                <Text keyboard>W/↑</Text> 前进 · <Text keyboard>S/↓</Text> 后退 ·{' '}
                <Text keyboard>A/←</Text> 原地左转 · <Text keyboard>D/→</Text> 原地右转 ·{' '}
                <Text keyboard>空格</Text> 急停
              </div>
              <div
                style={{
                  display: 'grid', gridTemplateColumns: 'repeat(3, 1fr)', gap: 12,
                  maxWidth: 420, margin: '12px auto 0',
                }}
                onPointerLeave={() => endHold('pointer_leave')}
                onPointerCancel={() => endHold('pointer_cancel')}
                onContextMenu={e => e.preventDefault()}
              >
                {DIRS.map(d => (
                  <Button
                    key={d.action}
                    style={{ gridColumn: d.col, gridRow: d.row, height: 84, fontSize: 15 }}
                    type={holding === d.action ? 'primary' : 'default'}
                    danger={false}
                    disabled={!gate}
                    icon={d.icon}
                    onPointerDown={e => { e.currentTarget.setPointerCapture?.(e.pointerId); startHold(d.action); }}
                    onPointerUp={() => endHold('pointer_up')}
                    onPointerLeave={() => endHold('pointer_leave')}
                    onKeyDown={e => { if (e.key === ' ' || e.key === 'Enter') return; }}
                  >
                    {d.label}
                  </Button>
                ))}
                <Button
                  style={{
                    gridColumn: 2, gridRow: 2, height: 84, fontSize: 16, fontWeight: 700,
                    background: C.danger, color: '#fff', borderColor: C.danger,
                  }}
                  icon={<PauseCircleOutlined />}
                  disabled={!hasSession}   /* 停止不依赖 gate：只要还有控制权就能点 */
                  onClick={stopNow}
                >
                  停止
                </Button>
              </div>
              <Alert
                style={{ marginTop: 16 }}
                type={gate ? 'success' : 'warning'}
                showIcon
                message={gate ? '按住方向键或拖动圆盘才会动，松手立即停' : `方向控制已置灰：${gateHint || '条件不满足'}（停止按钮仍可用）`}
                description={
                  <>
                    松手 / 指针滑出 / 页面失焦 / 切到后台 / 控制通道断开 / 车端反馈超过 300ms 未更新，都会自动停车。
                    <br />
                    左转、右转是<strong>原地自转</strong>（只给角速度，不前进）；当前版本不支持"边前进边转"的弧线，
                    需要拐弯请先原地转好再前进。摇杆与键盘同样只量化到这 4 个方向，斜向拖动不会斜着走。
                  </>
                }
              />
            </Card>

            <Card variant="outlined" style={{ borderColor: C.border }} title="控制权">
              <Space wrap>
                {!hasSession
                  ? <Button type="primary" loading={busy} disabled={connState !== 'LIVE'} onClick={acquire}>
                    申请控制
                  </Button>
                  : <>
                    <Button loading={busy} onClick={() => release()}>释放控制</Button>
                    <Tag color="processing">session {session.state}</Tag>
                    <Text type="secondary" style={{ fontSize: 12 }}>lease {session.lease_id?.slice(0, 8)}…</Text>
                  </>}
                <Button icon={<PoweroffOutlined />} danger disabled={!hasSession} onClick={stopNow}>
                  紧急停止
                </Button>
              </Space>
            </Card>
          </Col>

          <Col xs={24} lg={10}>
            <Card variant="outlined" style={{ borderColor: C.border, marginBottom: 16 }} title="车端遥测">
              {status ? (
                <Row gutter={[12, 12]}>
                  <Col span={12}><Text type="secondary">反馈年龄</Text><div>{status.feedback_age_ms ?? '-'} ms</div></Col>
                  <Col span={12}><Text type="secondary">电量</Text><div>{status.battery_percent ?? '-'} %</div></Col>
                  <Col span={12}><Text type="secondary">速度</Text><div>{status.velocity?.vx_mps ?? '-'} m/s</div></Col>
                  <Col span={12}><Text type="secondary">角速度</Text><div>{status.velocity?.wz_radps ?? '-'} rad/s</div></Col>
                  <Col span={12}><Text type="secondary">停车状态</Text><div>{status.stop_state || '-'}</div></Col>
                  <Col span={12}><Text type="secondary">底盘模式</Text><div>{status.chassis_control_mode ?? '-'}</div></Col>
                  <Col span={24}>
                    <Text type="secondary">故障码：</Text>
                    {(status.fault_codes || []).length
                      ? (status.fault_codes || []).map(f => <Tag key={f} color="red">{f}</Tag>)
                      : <Text type="secondary">无</Text>}
                  </Col>
                  <Col span={24}>
                    <Text type="secondary">能力：</Text>
                    {Object.entries(status.capabilities || {}).map(([k, v]) => (
                      <Tag key={k} color={v?.supported && v?.verified ? 'green' : 'default'}>
                        {k}{v?.verified ? '' : '(未验证)'}
                      </Tag>
                    ))}
                  </Col>
                  {status.deny_reasons?.length > 0 && (
                    <Col span={24}><Alert type="error" showIcon message={`车端拒绝：${status.deny_reasons.join(',')}`} /></Col>
                  )}
                </Row>
              ) : <Empty description="暂无车端数据" />}
            </Card>

            <Card variant="outlined" style={{ borderColor: C.border }} title="操作日志">
              {logs.length === 0 ? <Text type="secondary">暂无</Text> : logs.map((l, i) => (
                <div key={i} style={{ fontSize: 12, padding: '3px 0', color: l.level === 'error' ? C.danger : l.level === 'warn' ? '#d97706' : C.text }}>
                  <span style={{ color: C.muted, marginRight: 8 }}>{l.t}</span>{l.text}
                </div>
              ))}
            </Card>
          </Col>
        </Row>
      )}
    </div>
  );
}
