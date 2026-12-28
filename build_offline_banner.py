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
 if(!off.length)return null;
 const age=t=>{if(!t)return null;const m=Math.floor((now-new Date(t).getTime())/60000);if(!Number.isFinite(m)||m<0)return null;if(m<1)return '不足 1 分钟';if(m<60)return m+' 分钟';const h=Math.floor(m/60);return h<24?(m%60?h+' 小时 '+(m%60)+' 分':h+' 小时'):Math.floor(h/24)+' 天 '+(h%24)+' 小时';};
 const row=(h,c)=>(0,gC.jsxs)('div',{style:{display:'flex',alignItems:'flex-start',gap:8,fontSize:12},children:[(0,gC.jsx)('span',{style:{width:7,height:7,borderRadius:'50%',background:c,marginTop:5,flexShrink:0,display:'inline-block'}}),(0,gC.jsx)('span',{style:{fontWeight:700},children:h.name}),(0,gC.jsx)('span',{children:h.stateLabel||'离线'}),h.fetchedAt?(0,gC.jsxs)('span',{children:['最后上报 ',_S(h.fetchedAt,'short'),'（已 ',age(h.fetchedAt),' 未更新）']}):null]},h.key);
 return (0,gC.jsxs)('div',{style:{marginBottom:16},children:[
  (0,gC.jsxs)('div',{style:{border:'1px solid rgba(199,53,53,0.35)',background:'#FBECEC',borderRadius:10,padding:'10px 14px',display:'flex',flexDirection:'column',gap:6},children:[
   (0,gC.jsx)('div',{style:{fontSize:13,fontWeight:700,color:'#C73535'},children:'⚠ '+off.length+' 个棚已掉线 · 数据停止更新，请检查现场供电与网络'}),
   off.map(h=>row(h,'#C73535'))
  ]})
 ]});
}
function qB(e){"""
FUNC_OLD = 'function qB(e){'
ANCHOR_OLD = 'className:"jy-overview",style:{padding:24,background:_B,minHeight:"100vh",color:EB,maxWidth:1500,margin:"0 auto"},children:[(0,gC.jsxs)("div",{style:{display:"flex",alignItems:"flex-end",gap:12,marginBottom:18,flexWrap:"wrap"'

# ── P5: 首页"棚区当前数据"（/dashboard，customer-overview）离线告警横幅 ──
#    实际导航"园区总览"渲染的是这个组件；qB 是旧版备援页，两者都加横幅
BANNER_HOME = """function jyHomeBan(o){
 if(!o||!o.length)return null;
 const now=Date.now();
 const age=t=>{const m=Math.floor((now-new Date(t).getTime())/60000);if(!Number.isFinite(m)||m<0)return null;if(m<1)return '不足 1 分钟';if(m<60)return m+' 分钟';const h=Math.floor(m/60);return h<24?(m%60?h+' 小时 '+(m%60)+' 分':h+' 小时'):Math.floor(h/24)+' 天 '+(h%24)+' 小时';};
 const off=o.filter(h=>h.data_at&&now-new Date(h.data_at).getTime()>1800000);
 if(!off.length)return null;
 const row=(h,c)=>(0,gC.jsxs)('div',{style:{display:'flex',alignItems:'flex-start',gap:8,fontSize:12},children:[(0,gC.jsx)('span',{style:{width:7,height:7,borderRadius:'50%',background:c,marginTop:5,flexShrink:0,display:'inline-block'}}),(0,gC.jsx)('span',{style:{fontWeight:700},children:h.name}),(0,gC.jsxs)('span',{children:['数据时间 ',_S(h.data_at,'short'),'（已 ',age(h.data_at),' 未更新）']})]},h.id||h.name);
 return (0,gC.jsxs)('div',{style:{marginBottom:16},children:[
  (0,gC.jsxs)('div',{style:{border:'1px solid rgba(199,53,53,0.35)',background:'#FBECEC',borderRadius:10,padding:'10px 14px',display:'flex',flexDirection:'column',gap:6},children:[
   (0,gC.jsx)('div',{style:{fontSize:13,fontWeight:700,color:'#C73535'},children:'⚠ '+off.length+' 个棚数据已停止更新，可能已断电/断网'}),
   off.map(h=>row(h,'#C73535'))
  ]})
 ]});
}
function bC(e){"""
FUNC_HOME_OLD = 'function bC(e){'

# 首页 section 首位插入横幅
SECTION_OLD = 'className:"customer-overview",children:[(0,gC.jsxs)("header",{className:"customer-overview-heading"'

# 首页卡片"数据时间"：超过 30 分钟未更新 → 红色加粗 + "已停止更新"
DATATIME_OLD = 'className:"customer-data-time",children:["\\u6570\\u636e\\u65f6\\u95f4 ",(0,gC.jsx)("time",{dateTime:e.data_at,children:vC.format(new Date(e.data_at))})]})'
DATATIME_NEW = 'className:"customer-data-time",children:["\\u6570\\u636e\\u65f6\\u95f4 ",(0,gC.jsx)("time",{dateTime:e.data_at,style:jyHomeStale(e.data_at)?{color:"#C73535",fontWeight:700}:void 0,children:vC.format(new Date(e.data_at))}),jyHomeStale(e.data_at)?" \\u00b7 \\u5df2\\u505c\\u6b62\\u66f4\\u65b0":null]})'
STALE_FN = """function jyHomeStale(t){if(!t)return false;const d=Date.now()-new Date(t).getTime();return Number.isFinite(d)&&d>1800000;}
function jyTop(el){let n=el&&el.parentElement;while(n&&n!==document.body){if(n.scrollHeight>n.clientHeight+4&&n.scrollTop>0)return false;n=n.parentElement;}return window.scrollY<=0;}
function jyPtrInd(p,st){
 if(st===2)return (0,gC.jsxs)('div',{style:{display:'flex',alignItems:'center',justifyContent:'center',gap:10,height:56,marginBottom:10},children:[
  (0,gC.jsx)('span',{style:{width:24,height:24,borderRadius:'50%',border:'3px solid #CFE3DC',borderTopColor:'#0E8A6D',display:'inline-block',animation:'jySpin .8s linear infinite'}}),
  (0,gC.jsx)('span',{style:{fontSize:15,fontWeight:700,color:'#0E8A6D'},children:'\\u6b63\\u5728\\u5237\\u65b0\\u2026'}),
  (0,gC.jsx)('style',{children:'@keyframes jySpin{to{transform:rotate(360deg)}}'})
 ]});
 if(st===3)return (0,gC.jsx)('div',{style:{display:'flex',alignItems:'center',justifyContent:'center',gap:8,height:56,marginBottom:10,background:'#EFF7F3',borderRadius:10,margin:'0 0 10px'},children:(0,gC.jsx)('span',{style:{fontSize:15,fontWeight:700,color:'#0E8A6D'},children:'\\u2713 \\u5df2\\u5237\\u65b0'})});
 if(p<=0)return null;
 const r=Math.min(p/60,1);
 return (0,gC.jsxs)('div',{style:{display:'flex',alignItems:'center',justifyContent:'center',gap:10,height:Math.round(36+p*0.5),transition:'height .08s'},children:[
  (0,gC.jsx)('span',{style:{width:26,height:26,borderRadius:'50%',border:'3px solid #CFE3DC',borderTopColor:'#0E8A6D',display:'inline-block',transform:'rotate('+Math.round(r*270)+'deg) scale('+(0.55+0.45*r).toFixed(2)+')',transition:'transform .08s'}}),
  (0,gC.jsx)('span',{style:{fontSize:15,fontWeight:600,color:p>=60?'#0E8A6D':'#52635D'},children:p>=60?'\\u677e\\u5f00\\u5237\\u65b0':'\\u4e0b\\u62c9\\u5237\\u65b0'})
 ]});
}
"""

# ── P6: 首页移动端下拉刷新（pull-to-refresh）──
#    顶部下拉出现"下拉刷新/松开刷新"指示，松手（≥60px）重新拉取棚区数据
S1_OLD = 'const[o,i]=(0,m.useState)(null),[a,l]=(0,m.useState)(!1),[s,c]=(0,m.useState)(""),[u,d]=(0,m.useState)(1);'
S1_NEW = S1_OLD + 'const[jyPull,jySetPull]=(0,m.useState)(0),[jySt,jySetSt]=(0,m.useState)(0),[jyReloadKey,jySetReloadKey]=(0,m.useState)(0),jyTouch=(0,m.useRef)(-1);const jyPtrH={onTouchStart:e=>{jyTouch.current=jyTop(e.currentTarget)?e.touches[0].clientY:-1;},onTouchMove:e=>{if(jyTouch.current<0)return;const d=e.touches[0].clientY-jyTouch.current;jySetPull(d>0&&jyTop(e.currentTarget)?Math.min(Math.round(d),120):0);},onTouchEnd:()=>{const p=jyPull;jyTouch.current=-1;jySetPull(0);if(p>=60){jySetSt(2);jySetReloadKey(v=>v+1);try{navigator.vibrate&&navigator.vibrate(30)}catch(e){}}}};(0,m.useEffect)(()=>{if(jySt===2){const t=setTimeout(()=>jySetSt(0),8000);return()=>clearTimeout(t);}if(jySt===3){const t=setTimeout(()=>jySetSt(0),1500);return()=>clearTimeout(t);}},[jySt]);(0,m.useEffect)(()=>{o&&jySt===2&&jySetSt(3);},[o]);'
S2_OLD = 'n.abort()}},[]);'
S2_NEW = 'n.abort()}},[jyReloadKey]);'
S3_OLD = '"section",{className:"customer-overview",children:[jyHomeBan(o),'  # 在 P5 注入之后定位
S3_NEW = '"section",{...jyPtrH,className:"customer-overview",children:[jyPtrInd(jyPull,jySt),jyHomeBan(o),'

data = raw
for tag, old, new in [('P1', P1_OLD, P1_NEW), ('P2', P2_OLD, P2_NEW), ('P3', P3_OLD, P3_NEW),
                      ('FUNC', FUNC_OLD, BANNER), ('ANCHOR', ANCHOR_OLD, None),
                      ('FUNC_HOME', FUNC_HOME_OLD, STALE_FN + BANNER_HOME),
                      ('SECTION', SECTION_OLD, None), ('DATATIME', DATATIME_OLD, DATATIME_NEW),
                      ('S1', S1_OLD, S1_NEW), ('S2', S2_OLD, S2_NEW), ('S3', S3_OLD, S3_NEW)]:
    ob, nb = b(old), (b(new) if new is not None else None)
    assert data.count(ob) == 1, tag + ' anchor not unique: ' + str(data.count(ob))
    if new is None:  # 在 children:[ 后插入
        i = data.index(b('children:['), data.index(ob))
        ins = b('jyOffBan(s),') if tag == 'ANCHOR' else b('jyHomeBan(o),')
        data = data[:i + len('children:[')] + ins + data[i + len('children:['):]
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
                'P3 device table online column offline -> red', 'P4 legacy overview offline/warn banner injected',
                'P5 /dashboard customer-overview: stale banner + red data-time (30min threshold)',
                'P6 mobile pull-to-refresh on /dashboard (>=60px triggers reload): large spinner indicator + refreshing/done states + haptic vibrate'],
}, indent=2, ensure_ascii=False).encode('utf-8'))
print('PASS offline-banner built ' + sha)
