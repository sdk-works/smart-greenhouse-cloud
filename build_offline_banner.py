from pathlib import Path
import hashlib, json

# 字节级外科手术补丁：全程 bytes，不做任何行尾/编码转换，保证 sha256 可复现
r = Path(__file__).parent
raw = (r / 'main.gallery-trends.js').read_bytes()
s = raw.decode('utf-8')  # 仅用于锚点定位校验，替换仍在文本域进行后按原样回写

def b(x): return x.encode('utf-8') if isinstance(x, str) else x

# ── P1: 首页/卡片在线状态点与文字 —— 离线改为主题红色高亮 ──
P1_OLD = 'background:t.is_online?tV:"#ccc",boxShadow:t.is_online?`0 0 6px ${tV}`:"none"}}),(0,gC.jsx)("span",{style:{color:t.is_online?nV:"#bbb",fontSize:12},children:t.is_online?"\\u5728\\u7ebf":"\\u79bb\\u7ebf"})'
P1_NEW = 'background:t.is_online?tV:"#C73535",boxShadow:t.is_online?`0 0 6px ${tV}`:"0 0 6px #C73535"}}),(0,gC.jsx)("span",{style:{color:t.is_online?nV:"#C73535",fontSize:12,fontWeight:t.is_online?400:700},children:t.is_online?"\\u5728\\u7ebf":"\\u79bb\\u7ebf"})'

# ── P2: 详情抽屉"状态"行 —— 离线红色加粗 ──
P2_OLD = 'style:{color:E.is_online?nV:"#bbb"},children:E.is_online?"\\u5728\\u7ebf":"\\u79bb\\u7ebf"'
P2_NEW = 'style:{color:E.is_online?nV:"#C73535",fontWeight:E.is_online?400:700},children:E.is_online?"\\u5728\\u7ebf":"\\u79bb\\u7ebf"'

# ── P3: 设备表"在线状态"列 —— 离线红点红字 ──
P3_OLD = 'background:t.is_online?Uje:"#ccc",display:"inline-block"}}),t.is_online?"\\u5728\\u7ebf":"\\u79bb\\u7ebf"]})'
P3_NEW = 'background:t.is_online?Uje:"#C73535",display:"inline-block"}}),(0,gC.jsx)("span",{style:{color:t.is_online?Uje:"#C73535",fontWeight:t.is_online?400:700},children:t.is_online?"\\u5728\\u7ebf":"\\u79bb\\u7ebf"})]})'

# ── P4: 园区总览页顶部注入离线告警横幅 ──
BANNER = """function jyOffBan(s){
 if(!s||!s.length)return null;
 const now=Date.now();
 const off=s.filter(h=>('hist'===h.stateClass&&h.stale)||'bad'===h.stateClass);
 const nodata=s.filter(h=>'warn'===h.stateClass);
 if(!off.length&&!nodata.length)return null;
 const age=t=>{if(!t)return null;const m=Math.floor((now-new Date(t).getTime())/60000);if(!Number.isFinite(m)||m<0)return null;if(m<1)return '不足 1 分钟';if(m<60)return m+' 分钟';const h=Math.floor(m/60);return h<24?(m%60?h+' 小时 '+(m%60)+' 分':h+' 小时'):Math.floor(h/24)+' 天 '+(h%24)+' 小时';};
 const row=(h,c)=>(0,gC.jsxs)('div',{style:{display:'flex',alignItems:'flex-start',gap:8,fontSize:12},children:[(0,gC.jsx)('span',{style:{width:7,height:7,borderRadius:'50%',background:c,marginTop:5,flexShrink:0,display:'inline-block'}}),(0,gC.jsx)('span',{style:{fontWeight:700},children:h.name}),(0,gC.jsx)('span',{children:h.stateLabel||'离线'}),h.fetchedAt?(0,gC.jsxs)('span',{children:['最后上报 ',_S(h.fetchedAt,'short'),'（已 ',age(h.fetchedAt),' 未更新）']}):(0,gC.jsx)('span',{children:'从未收到上报'})]},h.key);
 return (0,gC.jsxs)('div',{style:{marginBottom:16},children:[
  off.length>0?(0,gC.jsxs)('div',{style:{border:'1px solid rgba(199,53,53,0.35)',background:'#FBECEC',borderRadius:10,padding:'10px 14px',display:'flex',flexDirection:'column',gap:6},children:[
   (0,gC.jsx)('div',{style:{fontSize:13,fontWeight:700,color:'#C73535'},children:'⚠ '+off.length+' 个棚已掉线 · 数据停止更新，请检查现场供电与网络'}),
   off.map(h=>row(h,'#C73535'))
  ]}):null,
  nodata.length>0?(0,gC.jsxs)('div',{style:{border:'1px solid rgba(184,100,8,0.35)',background:'#FFF7E8',borderRadius:10,padding:'10px 14px',marginTop:off.length?8:0,display:'flex',flexDirection:'column',gap:6},children:[
   (0,gC.jsx)('div',{style:{fontSize:13,fontWeight:600,color:'#B86408'},children:'○ '+nodata.length+' 个棚暂无有效数据'}),
   nodata.map(h=>row(h,'#D9A000'))
  ]}):null
 ]});
}
function qB(e){"""
FUNC_OLD = 'function qB(e){'
ANCHOR_OLD = 'className:"jy-overview",style:{padding:24,background:_B,minHeight:"100vh",color:EB,maxWidth:1500,margin:"0 auto"},children:[(0,gC.jsxs)("div",{style:{display:"flex",alignItems:"flex-end",gap:12,marginBottom:18,flexWrap:"wrap"'

data = raw
for tag, old, new in [('P1', P1_OLD, P1_NEW), ('P2', P2_OLD, P2_NEW), ('P3', P3_OLD, P3_NEW),
                      ('FUNC', FUNC_OLD, BANNER), ('ANCHOR', ANCHOR_OLD, None)]:
    ob, nb = b(old), (b(new) if new is not None else None)
    assert data.count(ob) == 1, tag + ' anchor not unique: ' + str(data.count(ob))
    if new is None:  # ANCHOR：在 children:[ 后插入横幅调用
        i = data.index(b('children:['), data.index(ob))
        data = data[:i + len('children:[')] + b('jyOffBan(s),') + data[i + len('children:['):]
    else:
        data = data.replace(ob, nb)

out = r / 'main.offline-banner.js'
out.write_bytes(data)  # bytes 写入，行尾保持原样
sha = hashlib.sha256(data).hexdigest()
(r / 'manifest-offline-banner.json').write_bytes(json.dumps({
    'sha256': sha,
    'filename': 'main.' + sha[:8] + '.offline-banner.js',
    'base': 'main.87344e40.gallery-trends.js (sha256 87344e40…, md5 5806f631…, 与线上部署逐字节一致)',
    'changes': ['P1 card dot/text offline -> red', 'P2 drawer status offline -> red bold',
                'P3 device table online column offline -> red', 'P4 overview offline/warn banner injected'],
}, indent=2, ensure_ascii=False).encode('utf-8'))
print('PASS offline-banner built ' + sha)
